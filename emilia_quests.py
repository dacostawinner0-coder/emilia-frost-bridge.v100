"""Quêtes hebdomadaires du staff → points de staff bonus.

Chaque lundi (UTC), chaque membre du staff reçoit en MP 3 quêtes tirées parmi :
messages, minutes en vocal, tickets traités, actions de modération. Les objectifs
et les récompenses grandissent avec le niveau staff. Chaque quête terminée ajoute
des points de staff bonus (qui comptent pour monter de grade et pour l'activité
récente anti-derank) ; les 3 quêtes terminées rapportent en plus un bonus de semaine.

Commandes
  !quetes (!quests)     tes quêtes de la semaine et ta progression (staff).
  +questsend            génère maintenant les quêtes manquantes pour tout le staff.
  +questpoints <x>      multiplicateur des récompenses (0.1 à 10, défaut 1).
  +questtoggle on|off   activer / couper les quêtes sur ce serveur.

Le suivi se fait par comparaison avec les compteurs de emilia_staff (messages, vocal,
tickets, modération) relevés à la création de la quête : rien n'est compté deux fois.
"""
from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import tasks

# colonne de staff_points → modèle de quête
TEMPLATES = {
    "messages":      {"label": "💬 Envoyer {n} messages",             "target": 150, "reward": 150},
    "voice_minutes": {"label": "🎙️ Passer {n} minutes en vocal",      "target": 90,  "reward": 200},
    "tickets":       {"label": "🎫 Traiter {n} tickets",              "target": 3,   "reward": 200},
    "moderation":    {"label": "🛡️ Faire {n} actions de modération",  "target": 3,   "reward": 150},
}
QUESTS_PER_WEEK = 3
MIN_REMAINING = 2 * 86400   # pas de quêtes automatiques s'il reste moins de 2 jours de semaine
WEEKLY_BONUS = 250
SCALE_PER_LEVEL = 0.15
MAX_SCALE = 2.5


# ── semaine ──────────────────────────────────────────────────────────
def week_key(ts: float | None = None) -> str:
    iso = datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def week_end(ts: float | None = None) -> int:
    """Début de la semaine suivante (lundi 00:00 UTC), en timestamp."""
    d = datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc)
    monday = (d - timedelta(days=d.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((monday + timedelta(days=7)).timestamp())


# ── base de données ──────────────────────────────────────────────────
def prepare_db(est, db) -> None:
    est.init_staff_db(db)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS staff_quests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        week_key TEXT NOT NULL, kind TEXT NOT NULL,
        target INTEGER NOT NULL, reward INTEGER NOT NULL, baseline INTEGER NOT NULL DEFAULT 0,
        done INTEGER NOT NULL DEFAULT 0, done_at INTEGER,
        UNIQUE (guild_id, user_id, week_key, kind)
    );
    """)
    est._ensure_column(db, "staff_points", "bonus_points", "INTEGER NOT NULL DEFAULT 0")
    db.commit()


def _cfg_float(est, db, guild_id: int, key: str, default: float) -> float:
    raw = est.ef.config_get(db, guild_id, key)
    try:
        return float(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def quests_enabled(est, db, guild_id: int) -> bool:
    return (est.ef.config_get(db, guild_id, "staff_quests_enabled", "1") or "1") == "1"


def scale_for(level: int) -> float:
    return min(MAX_SCALE, 1 + SCALE_PER_LEVEL * max(0, level))


def generate_for(est, db, guild_id: int, user_id: int, wk: str, rng=random):
    """Crée les quêtes de la semaine si elles n'existent pas. Renvoie la liste créée (ou [])."""
    exists = db.execute("SELECT 1 FROM staff_quests WHERE guild_id=? AND user_id=? AND week_key=? LIMIT 1",
                        (guild_id, user_id, wk)).fetchone()
    if exists:
        return []
    row = est.get_points(db, guild_id, user_id)
    mult = max(0.1, min(10.0, _cfg_float(est, db, guild_id, "staff_quest_mult", 1.0)))
    scale = scale_for(row["level"])
    created = []
    for kind in rng.sample(list(TEMPLATES), QUESTS_PER_WEEK):
        tpl = TEMPLATES[kind]
        target = max(1, round(tpl["target"] * scale))
        reward = max(1, round(tpl["reward"] * scale * mult))
        db.execute("INSERT INTO staff_quests (guild_id, user_id, week_key, kind, target, reward, baseline) "
                   "VALUES (?,?,?,?,?,?,?)", (guild_id, user_id, wk, kind, target, reward, row[kind]))
        created.append({"kind": kind, "target": target, "reward": reward})
    db.execute("INSERT INTO staff_quests (guild_id, user_id, week_key, kind, target, reward, baseline) "
               "VALUES (?,?,?,?,?,?,0)", (guild_id, user_id, wk, "weekly", QUESTS_PER_WEEK,
                                          max(1, round(WEEKLY_BONUS * mult))))
    db.commit()
    return created


def quests_of(db, guild_id: int, user_id: int, wk: str):
    return db.execute("SELECT * FROM staff_quests WHERE guild_id=? AND user_id=? AND week_key=? "
                      "ORDER BY id", (guild_id, user_id, wk)).fetchall()


def progress_of(points_row, quest) -> int:
    return max(0, points_row[quest["kind"]] - quest["baseline"])


def _award(db, guild_id: int, user_id: int, quest) -> None:
    ts = int(time.time())
    db.execute("UPDATE staff_quests SET done=1, done_at=? WHERE id=?", (ts, quest["id"]))
    db.execute("UPDATE staff_points SET bonus_points=bonus_points+? WHERE guild_id=? AND user_id=?",
               (quest["reward"], guild_id, user_id))
    db.execute("INSERT INTO staff_activity_log (guild_id, user_id, kind, points, ts) VALUES (?,?,?,?,?)",
               (guild_id, user_id, "quest", quest["reward"], ts))


def complete_ready(est, db, guild_id: int, user_id: int, wk: str):
    """Valide les quêtes atteintes. Renvoie (quêtes terminées, bonus de semaine ou None)."""
    rows = quests_of(db, guild_id, user_id, wk)
    if not rows:
        return [], None
    pts = est.get_points(db, guild_id, user_id)
    finished = []
    for quest in rows:
        if quest["done"] or quest["kind"] == "weekly":
            continue
        if progress_of(pts, quest) >= quest["target"]:
            _award(db, guild_id, user_id, quest)
            finished.append(quest)
    bonus = None
    weekly = next((r for r in rows if r["kind"] == "weekly"), None)
    if weekly is not None and not weekly["done"]:
        left = db.execute("SELECT COUNT(*) FROM staff_quests WHERE guild_id=? AND user_id=? AND week_key=? "
                          "AND kind!='weekly' AND done=0", (guild_id, user_id, wk)).fetchone()[0]
        if left == 0:
            _award(db, guild_id, user_id, weekly)
            bonus = weekly
    db.commit()
    return finished, bonus


def _bar(value: int, total: int, length: int = 10) -> str:
    filled = length if total <= 0 else max(0, min(length, round(length * value / total)))
    return "█" * filled + "░" * (length - filled)


def _label(kind: str, target: int) -> str:
    return TEMPLATES[kind]["label"].format(n=target)


# ── branchement sur le bot ───────────────────────────────────────────
def apply(extra) -> None:
    est = extra.est
    ef = est.ef
    bot = est.bot
    connect = est.connect

    # le score de staff inclut les points bonus des quêtes
    original_score_of = est.score_of

    def score_with_bonus(db, guild_id, row):
        try:
            bonus = row["bonus_points"] or 0
        except (IndexError, KeyError):
            bonus = 0
        return original_score_of(db, guild_id, row) + bonus

    est.score_of = score_with_bonus

    new_commands = {"questsend", "questpoints", "questtoggle"}
    extra.STAFF_COMMANDS.update(new_commands)
    ef.STAFF_COMMANDS.update(new_commands)
    try:
        extra.CATEGORIES["🏅 Staff"] = set(extra.CATEGORIES["🏅 Staff"]) | new_commands | {"quetes"}
    except Exception:
        pass

    async def dm_quests(member, wk, quests):
        lines = [f"{_label(q['kind'], q['target'])} — **+{q['reward']} pts**" for q in quests]
        weekly = next((q for q in quests_in_db(member.guild.id, member.id, wk) if q["kind"] == "weekly"), None)
        text = ("❄ **Tes quêtes staff de la semaine** sur **" + member.guild.name + "**\n"
                + "\n".join(lines))
        if weekly:
            text += f"\n🏆 Les 3 terminées : **+{weekly['reward']} pts** bonus"
        text += f"\n⏳ Fin <t:{week_end()}:R> — suis ta progression avec `!quetes`."
        try:
            await member.send(text)
        except discord.HTTPException:
            pass

    def quests_in_db(guild_id, user_id, wk):
        db = connect()
        try:
            return quests_of(db, guild_id, user_id, wk)
        finally:
            db.close()

    async def generate_guild(guild, force=False):
        """Crée les quêtes manquantes du serveur. Renvoie le nombre de membres servis."""
        wk = week_key()
        db = connect()
        try:
            prepare_db(est, db)
            if not quests_enabled(est, db, guild.id):
                return 0
            if not force and ef.config_get(db, guild.id, "staff_quest_week") == wk:
                return 0
            if not force and week_end() - time.time() < MIN_REMAINING:
                return 0   # trop tard dans la semaine : on attend lundi
            members = [m for m in guild.members if not m.bot and est.is_staff_member(db, guild.id, m)]
            created = []
            for m in members:
                made = generate_for(est, db, guild.id, m.id, wk)
                if made:
                    created.append((m, made))
            ef.config_set(db, guild.id, "staff_quest_week", wk)
        finally:
            db.close()
        for m, made in created:
            await dm_quests(m, wk, made)
            await asyncio.sleep(1)
        return len(created)

    async def check_guild(guild):
        wk = week_key()
        db = connect()
        try:
            prepare_db(est, db)
            users = [r[0] for r in db.execute(
                "SELECT DISTINCT user_id FROM staff_quests WHERE guild_id=? AND week_key=? AND done=0",
                (guild.id, wk)).fetchall()]
            results = [(uid, *complete_ready(est, db, guild.id, uid, wk)) for uid in users]
        finally:
            db.close()
        for uid, finished, bonus in results:
            member = guild.get_member(uid)
            if member is None or (not finished and not bonus):
                continue
            lines = [f"✅ {_label(q['kind'], q['target'])} — **+{q['reward']} pts**" for q in finished]
            if bonus:
                lines.append(f"🏆 Semaine complète — **+{bonus['reward']} pts** bonus !")
            try:
                await member.send("❄ **Quête terminée** sur **" + guild.name + "**\n" + "\n".join(lines))
            except discord.HTTPException:
                pass

    @tasks.loop(minutes=5)
    async def quest_loop():
        for guild in list(bot.guilds):
            try:
                await generate_guild(guild)
                await check_guild(guild)
            except Exception as ex:
                print(f"quêtes ({guild.id}): {type(ex).__name__}: {ex}", flush=True)

    @quest_loop.before_loop
    async def _before_quest_loop():
        await bot.wait_until_ready()

    @bot.listen("on_ready")
    async def _start_quest_loop():
        if not quest_loop.is_running():
            quest_loop.start()

    # ── commandes ────────────────────────────────────────────────────
    @bot.command(name="quetes", aliases=["quests"], help="Tes quêtes staff de la semaine.")
    async def quetes(ctx):
        if ctx.guild is None:
            return
        wk = week_key()
        db = connect()
        try:
            prepare_db(est, db)
            if not est.is_staff_member(db, ctx.guild.id, ctx.author):
                await ctx.send("❄ Les quêtes sont réservées au staff.")
                return
            if not quests_enabled(est, db, ctx.guild.id):
                await ctx.send("❄ Les quêtes sont désactivées sur ce serveur.")
                return
            if (not quests_of(db, ctx.guild.id, ctx.author.id, wk)
                    and week_end() - time.time() < MIN_REMAINING):
                await ctx.send("📜 Les prochaines quêtes arrivent lundi (heure UTC).")
                return
            generate_for(est, db, ctx.guild.id, ctx.author.id, wk)
            finished, bonus = complete_ready(est, db, ctx.guild.id, ctx.author.id, wk)
            rows = quests_of(db, ctx.guild.id, ctx.author.id, wk)
            pts = est.get_points(db, ctx.guild.id, ctx.author.id)
            bonus_total = pts["bonus_points"] if "bonus_points" in pts.keys() else 0
        finally:
            db.close()
        fields = []
        weekly = None
        for q in rows:
            if q["kind"] == "weekly":
                weekly = q
                continue
            done = bool(q["done"])
            cur = q["target"] if done else min(q["target"], progress_of(pts, q))
            fields.append((("✅ " if done else "🔸 ") + _label(q["kind"], q["target"]),
                           f"{_bar(cur, q['target'])}  {cur}/{q['target']} — **+{q['reward']} pts**", False))
        if weekly:
            fields.append(("🏆 Semaine complète",
                           ("✅ Obtenu" if weekly["done"] else "Termine les 3 quêtes")
                           + f" — **+{weekly['reward']} pts**", False))
        fields.append(("✨ Points bonus gagnés (total)", str(bonus_total), True))
        fields.append(("⏳ Renouvellement", f"<t:{week_end()}:R>", True))
        embed = ef.frost_embed(title=f"📜 Quêtes staff — {ctx.author.display_name}",
                               desc="Chaque quête terminée ajoute des points de staff.",
                               color=ef.FROST, fields=fields)
        await ctx.send(embed=embed)

    @bot.command(name="questsend", help="Générer maintenant les quêtes manquantes du staff (admins).")
    async def questsend(ctx):
        if not ef.admin_check(ctx):
            await ctx.send(ef.q("no_perm"))
            return
        served = await generate_guild(ctx.guild, force=True)
        await ctx.send(f"📜 Quêtes envoyées à **{served}** membre(s) du staff.")

    @bot.command(name="questpoints", help="Multiplicateur des récompenses de quêtes (admins). <x>")
    async def questpoints(ctx, multiplier: float):
        if not ef.admin_check(ctx):
            await ctx.send(ef.q("no_perm"))
            return
        if not 0.1 <= multiplier <= 10:
            await ctx.send("❄ Choisis un multiplicateur entre 0.1 et 10.")
            return
        db = connect()
        try:
            ef.config_set(db, ctx.guild.id, "staff_quest_mult", str(multiplier))
        finally:
            db.close()
        await ctx.send(f"✅ Récompenses des quêtes ×**{multiplier}** (à partir des prochaines quêtes générées).")

    @bot.command(name="questtoggle", help="Activer/couper les quêtes staff (admins). on | off")
    async def questtoggle(ctx, state: str):
        if not ef.admin_check(ctx):
            await ctx.send(ef.q("no_perm"))
            return
        state = state.lower()
        if state not in ("on", "off"):
            await ctx.send("❄ Utilise `on` ou `off`.")
            return
        db = connect()
        try:
            ef.config_set(db, ctx.guild.id, "staff_quests_enabled", "1" if state == "on" else "0")
        finally:
            db.close()
        await ctx.send("✅ Quêtes staff **activées**." if state == "on" else "✅ Quêtes staff **coupées**.")
