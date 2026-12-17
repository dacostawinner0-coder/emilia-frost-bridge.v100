"""Staff+ : absences, évaluation hebdomadaire personnalisée, rankup/derank multi-niveaux.

ABSENCES
  +absencepanel [#salon]   panneau à deux boutons « Absence » / « Retour » (staff).
      Absence → fenêtre privée (raison + durée) → annonce dans le salon du panneau.
      Une absence protège du derank. Activité détectée → absence retirée + MP.
      Fin de durée → MP « tu prolonges ? » ; sans réponse sous 24 h → +2 semaines ;
      toujours rien → alerte au log avancé (admins) : Retirer / La laisser.

ÉVALUATION (chaque semaine, en UTC)
  Première semaine d'un staff = calibrage : le bot mesure son activité (messages,
  vocal, tickets, modération, quêtes, régularité) et en fait son exigence personnelle.
  Ensuite, chaque semaine : note sur 100 comparée à lui-même.
      ≥ 70 : monte de 1 à 3 niveaux (≥ 70 : +1, ≥ 80 : +2, ≥ 90 : +3).
             Jusqu'au niveau 10 : automatique. Au-delà : demande de rankup.
      50-70 : rien, MP « tu es à X, monte encore ».
      < 50  : avertissement ; deux semaines de suite → derank (1 niveau, 2 si < 20).

DEMANDES DE RANKUP (> niveau 10)
  Envoyées au log avancé et en MP aux rangs supérieurs. Seul un rang STRICTEMENT
  supérieur à celui du demandeur (ou le propriétaire du bot) peut accepter/refuser.
  Refus : le membre reste, et la même demande revient à l'évaluation suivante.

COMMANDES
  +staffannounce [#salon|off]   salon public des montées/derank.
  +staffrank <niveau> @rôle      rôle facultatif pour un niveau > 10.
  +staffup / +staffdown @membre <raison>   montée/descente manuelle (raison obligatoire,
      uniquement sur un rang inférieur au sien, jamais au-dessus du niveau 10).
  +calibrage @membre [reset]     voir / relancer le calibrage d'un membre.
  +staffeval                      lancer l'évaluation maintenant (propriétaire du bot).
  !mescommandes                   tes commandes selon tes permissions, en MP.
"""
from __future__ import annotations

import asyncio
import json
import re
import time

import discord
from discord.ext import tasks

ABS_MAX_DAYS = 30
ABS_ACTIVITY_POINTS = 10
ASK_GRACE = 24 * 3600
WAIT_EXTRA = 14 * 24 * 3600
CALIB_SECONDS = 7 * 24 * 3600
BRANCH_REMIND = 3 * 24 * 3600
PROTECT_AFTER_UP = 14 * 24 * 3600
HIST_WEEKS = 4
SCORE_UP, SCORE_DOWN = 70, 50
WEIGHTS = {"ticket": 25, "message": 20, "voice": 20, "moderation": 15, "quest": 10, "days": 10}
FLOORS = {"message": 30, "voice": 30, "ticket": 25, "moderation": 15, "quest": 50, "days": 2}
KINDS = ("message", "voice", "ticket", "moderation", "quest")
LABELS = {"message": "💬 Messages", "voice": "🎙️ Vocal", "ticket": "🎫 Tickets",
          "moderation": "🛡️ Modération", "quest": "📜 Quêtes", "days": "📅 Régularité"}


def _now() -> int:
    return int(time.time())


# ── fonctions pures ──────────────────────────────────────────────────
_DUR = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*([a-zéèû]*)\s*$", re.I)
_UNITS = {"h": 3600, "heure": 3600, "heures": 3600, "j": 86400, "jour": 86400, "jours": 86400,
          "d": 86400, "day": 86400, "days": 86400, "s": 7 * 86400, "sem": 7 * 86400,
          "semaine": 7 * 86400, "semaines": 7 * 86400, "w": 7 * 86400,
          "m": 30 * 86400, "mois": 30 * 86400}


def parse_duration(text: str):
    """« 3j », « 12h », « 2 semaines », « 1 mois » → secondes (None si illisible)."""
    m = _DUR.match(text or "")
    if not m:
        return None
    unit = (m.group(2) or "j").lower()
    if unit not in _UNITS:
        return None
    seconds = int(float(m.group(1).replace(",", ".")) * _UNITS[unit])
    return seconds if seconds > 0 else None


def baseline_of(history: list) -> dict:
    n = max(1, len(history))
    return {k: sum(h.get(k, 0) for h in history) / n for k in WEIGHTS}


def score_week(values: dict, history: list):
    """Note sur 100 par rapport à soi-même. Renvoie (note, détail par statistique)."""
    base = baseline_of(history)
    included = [k for k in WEIGHTS if base[k] > 0] or ["message"]
    total = weight_sum = 0.0
    detail = {}
    for k in included:
        ref = max(base[k], FLOORS[k])
        ratio = values.get(k, 0) / ref
        s = max(0.0, min(100.0, 60 + 40 * (ratio - 1)))
        detail[k] = round(s)
        total += WEIGHTS[k] * s
        weight_sum += WEIGHTS[k]
    return round(total / weight_sum, 1), detail


def decide(score: float, level: int, low_weeks: int):
    """('up', pas) | ('mid', 0) | ('low', semaines) | ('down', pas)."""
    if score >= SCORE_UP:
        return "up", (3 if score >= 90 else 2 if score >= 80 else 1)
    if score >= SCORE_DOWN:
        return "mid", 0
    low = low_weeks + 1
    if low >= 2 and level > 1:
        return "down", (2 if score <= 25 else 1)
    return "low", low


def ts(t: int, style: str = "F") -> str:
    return f"<t:{int(t)}:{style}>"


# ── base de données ──────────────────────────────────────────────────
def prepare_db(est, db) -> None:
    est.init_staff_db(db)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS sp_absence (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, channel_id INTEGER,
        reason TEXT, started_at INTEGER NOT NULL, ends_at INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'active', ask_at INTEGER, wait_until INTEGER,
        PRIMARY KEY (guild_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS sp_profile (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, started_at INTEGER NOT NULL,
        calibrated INTEGER NOT NULL DEFAULT 0, history TEXT NOT NULL DEFAULT '[]',
        low_weeks INTEGER NOT NULL DEFAULT 0, protect_until INTEGER NOT NULL DEFAULT 0,
        last_score REAL, PRIMARY KEY (guild_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS sp_request (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        from_level INTEGER NOT NULL, to_level INTEGER NOT NULL, score REAL, stats TEXT,
        status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL,
        decided_by INTEGER, decided_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS sp_branch (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, level INTEGER NOT NULL,
        options TEXT NOT NULL, created_at INTEGER NOT NULL, reminded INTEGER NOT NULL DEFAULT 0,
        old_level INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    );
    """)
    db.commit()


def week_metrics(db, guild_id: int, user_id: int, since: int, until: int) -> dict:
    out = {k: 0.0 for k in KINDS}
    for kind, pts in db.execute(
            "SELECT kind, COALESCE(SUM(points),0) FROM staff_activity_log "
            "WHERE guild_id=? AND user_id=? AND ts>=? AND ts<? GROUP BY kind",
            (guild_id, user_id, since, until)).fetchall():
        if kind in out:
            out[kind] += pts
    out["days"] = db.execute(
        "SELECT COUNT(DISTINCT date(ts,'unixepoch')) FROM staff_activity_log "
        "WHERE guild_id=? AND user_id=? AND ts>=? AND ts<? AND kind!='quest'",
        (guild_id, user_id, since, until)).fetchone()[0]
    return out


def level_of(db, guild_id: int, user_id: int) -> int:
    row = db.execute("SELECT level FROM staff_points WHERE guild_id=? AND user_id=?",
                     (guild_id, user_id)).fetchone()
    return row[0] if row else 0


def can_decide(db, ef, guild_id: int, actor_id: int, target_level: int) -> bool:
    """Seul un rang STRICTEMENT supérieur (ou le propriétaire du bot) peut décider."""
    return actor_id == ef.OWNER_ID or level_of(db, guild_id, actor_id) > target_level


# ── fenêtre privée d'absence ─────────────────────────────────────────
class AbsenceModal(discord.ui.Modal):
    def __init__(self, handler, title="Absence", with_reason=True):
        super().__init__(title=title)
        self.handler = handler
        self.with_reason = with_reason
        self.reason = discord.ui.TextInput(label="Raison", style=discord.TextStyle.paragraph,
                                           max_length=300, required=with_reason)
        self.duration = discord.ui.TextInput(label="Durée (ex : 3j, 12h, 2 semaines)", max_length=20)
        if with_reason:
            self.add_item(self.reason)
        self.add_item(self.duration)

    async def on_submit(self, interaction: discord.Interaction):
        await self.handler(interaction, str(self.reason.value) if self.with_reason else "",
                           str(self.duration.value))


# ── branchement sur le bot ───────────────────────────────────────────
def apply(extra) -> None:
    est = extra.est
    ef = est.ef
    bot = est.bot
    connect = est.connect
    import emilia_help_patch as hp

    state = {"ready": False}

    def cfg(db, gid, key, default=None):
        return ef.config_get(db, gid, key, default)

    # ── annonces et commandes autorisées ─────────────────────────────
    async def announce(guild, member, old_level, new_level, branch):
        db = connect()
        try:
            cid = cfg(db, guild.id, "sp_announce_channel")
        finally:
            db.close()
        ch = guild.get_channel(int(cid)) if cid else None
        if ch is None:
            return
        up = new_level > old_level
        tail = f" — {branch}" if branch and branch != est.DEFAULT_BRANCH else ""
        try:
            await ch.send(
                embed=ef.frost_embed(
                    title="⬆️ Rankup staff" if up else "⬇️ Derank staff",
                    desc=f"{member.mention} : niveau **{old_level}** → **{new_level}**{tail}",
                    color=ef.ICE if up else ef.RED),
                allowed_mentions=discord.AllowedMentions(users=True))
        except discord.HTTPException:
            pass

    def mod_equiv(db, member) -> bool:
        g = member.guild
        if member.id == ef.OWNER_ID or g.owner_id == member.id:
            return True
        p = member.guild_permissions
        if p.administrator or p.moderate_members:
            return True
        rid = cfg(db, g.id, "mod_role_id")
        return bool(rid) and any(r.id == int(rid) for r in member.roles)

    def commands_text(member) -> list[str]:
        db = connect()
        try:
            is_mod = mod_equiv(db, member)
        finally:
            db.close()
        is_admin = est._is_admin_member(member)
        is_owner = member.id == ef.OWNER_ID
        groups: dict[str, list[str]] = {}
        for c in sorted(extra.bot.commands, key=lambda c: c.name):
            if c.hidden:
                continue
            kind = hp._command_kind(extra, c)
            cat = hp._category_for(extra, c)
            if kind == "owner" and not is_owner:
                continue
            if kind == "staff" and not (is_mod or is_admin):
                continue
            if "Administration" in cat and not is_admin:
                continue
            prefix = {"member": "!", "staff": "+", "owner": "w."}.get(kind, "!")
            groups.setdefault(cat, []).append(f"`{prefix}{c.name}`")
        chunks, cur = [], "❄ **Tes commandes** (selon tes permissions et tes rôles)\n"
        for cat in sorted(groups):
            line = f"\n**{cat}** : " + " ".join(groups[cat])
            if len(cur) + len(line) > 1900:
                chunks.append(cur)
                cur = ""
            cur += line
        chunks.append(cur)
        return chunks

    async def send_commands(member) -> bool:
        try:
            for part in commands_text(member):
                await member.send(part)
            return True
        except discord.HTTPException:
            return False

    # ── changement de niveau (jusqu'à l'infini) ──────────────────────
    async def change_level(guild, member, new_level, *, actor_text, reason="", kind):
        db = connect()
        try:
            prepare_db(est, db)
            row = est.get_points(db, guild.id, member.id)
            old_level, old_branch = row["level"], row["branch"]
            if new_level == old_level:
                return None
            names = [o["branch"] for o in est.branches_at(db, guild.id, new_level)]
            pending = False
            if kind == "up" and len(names) > 1 and old_branch not in names:
                branch, pending = est.DEFAULT_BRANCH, True
            elif old_branch in names:
                branch = old_branch
            elif names:
                branch = names[0]
            else:
                branch = old_branch
            on_wait = await est._assign_branch_role(db, member, new_level, branch, old_level, old_branch)
            db.execute("UPDATE staff_points SET level=?, branch=?, last_change_at=? WHERE guild_id=? AND user_id=?",
                       (new_level, branch, _now(), guild.id, member.id))
            if pending:
                opts = [(o["branch"], o["label"] or o["branch"]) for o in est.branches_at(db, guild.id, new_level)]
                db.execute("INSERT OR REPLACE INTO sp_branch (guild_id, user_id, level, options, created_at, reminded, old_level) "
                           "VALUES (?,?,?,?,?,0,?)", (guild.id, member.id, new_level, json.dumps(opts), _now(), old_level))
            ef.log_event(db, guild.id, member.id, "staff_rankup" if kind == "up" else "staff_derank",
                         f"{old_level}→{new_level} ({actor_text}) {reason}".strip())
            db.commit()
        finally:
            db.close()
        verb = "monte" if kind == "up" else "descend"
        await ef._log_general(guild, "🏅 Changement de niveau staff",
                              f"{member.mention} {verb} : **{old_level} → {new_level}** — {actor_text}"
                              + (f"\nRaison : {reason}" if reason else ""))
        note = "\n⚠️ Branche pleine : rôle d'attente posé." if on_wait else ""
        why = f"\nRaison : {reason}" if reason else ""
        try:
            await member.send(f"❄ Ton niveau de staff sur **{guild.name}** change : tu {verb} "
                              f"au **niveau {new_level}**.{why}{note}")
        except discord.HTTPException:
            pass
        if pending:
            await send_branch_menu(guild, member, new_level, opts)
        else:
            await announce(guild, member, old_level, new_level, branch)
            if kind == "up":
                await send_commands(member)
        return {"old": old_level, "new": new_level, "branch": branch, "pending": pending}

    async def send_branch_menu(guild, member, level, opts):
        select = discord.ui.Select(
            custom_id=f"sp:br:{guild.id}:{member.id}", placeholder="Choisis ta branche",
            options=[discord.SelectOption(label=str(lbl)[:100], value=str(b)) for b, lbl in opts][:25])
        view = discord.ui.View(timeout=None)
        view.add_item(select)
        try:
            await member.send(f"🏅 Tu passes **niveau {level}** sur **{guild.name}**. "
                              f"Choisis ta branche : les commandes auxquelles tu as accès te seront "
                              f"envoyées ensuite.", view=view)
        except discord.HTTPException:
            await ef._log_general(guild, "⚠️ Choix de branche",
                                  f"{member.mention} a ses MP fermés : il ne peut pas choisir sa branche.")

    # ── demandes de rankup (> niveau 10) ─────────────────────────────
    def request_view(req_id: int):
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label="Accepter", style=discord.ButtonStyle.success,
                                        custom_id=f"sp:rq:{req_id}:acc"))
        view.add_item(discord.ui.Button(label="Refuser", style=discord.ButtonStyle.danger,
                                        custom_id=f"sp:rq:{req_id}:ref"))
        return view

    async def create_request(guild, member, from_level, to_level, score, detail):
        db = connect()
        try:
            prepare_db(est, db)
            dup = db.execute("SELECT 1 FROM sp_request WHERE guild_id=? AND user_id=? AND status='pending'",
                             (guild.id, member.id)).fetchone()
            if dup:
                return None
            cur = db.execute("INSERT INTO sp_request (guild_id, user_id, from_level, to_level, score, stats, created_at) "
                             "VALUES (?,?,?,?,?,?,?)",
                             (guild.id, member.id, from_level, to_level, score, json.dumps(detail), _now()))
            req_id = cur.lastrowid
            db.commit()
            superiors = [r[0] for r in db.execute(
                "SELECT user_id FROM staff_points WHERE guild_id=? AND level>? ORDER BY level ASC LIMIT 15",
                (guild.id, from_level)).fetchall()]
        finally:
            db.close()
        stats = "\n".join(f"{LABELS[k]} : **{v}**/100" for k, v in detail.items())
        text = (f"{member.mention} demande le **niveau {to_level}** (actuellement {from_level}).\n"
                f"Note de la semaine : **{score}/100**\n{stats}\n\n"
                f"Seul un rang **supérieur au niveau {from_level}** (ou le propriétaire) peut décider.")
        await ef._log_admin(guild, "📨 Demande de rankup", text, view=request_view(req_id),
                            allowed_mentions=discord.AllowedMentions.none())
        for uid in superiors:
            sup = guild.get_member(uid)
            if sup is None or sup.bot:
                continue
            try:
                await sup.send(embed=ef.frost_embed(title=f"📨 Demande de rankup — {guild.name}", desc=text),
                               view=request_view(req_id))
            except discord.HTTPException:
                pass
        return req_id

    # ── évaluation hebdomadaire ──────────────────────────────────────
    async def calibrate_and_evaluate(guild, force=False):
        gid = guild.id
        db = connect()
        try:
            prepare_db(est, db)
            now_t = _now()
            week = time.strftime("%G-W%V", time.gmtime(now_t))
            rows = db.execute("SELECT user_id, level, branch, protected FROM staff_points WHERE guild_id=?",
                              (gid,)).fetchall()
            staff = []
            for r in rows:
                m = guild.get_member(r["user_id"])
                if m is None or m.bot or not est.is_staff_member(db, gid, m):
                    continue
                db.execute("INSERT OR IGNORE INTO sp_profile (guild_id, user_id, started_at) VALUES (?,?,?)",
                           (gid, r["user_id"], now_t))
                staff.append((m, r))
            db.commit()
            calibrated_now, report = set(), []
            for m, r in staff:
                p = db.execute("SELECT * FROM sp_profile WHERE guild_id=? AND user_id=?", (gid, m.id)).fetchone()
                if not p["calibrated"] and now_t >= p["started_at"] + CALIB_SECONDS:
                    metrics = week_metrics(db, gid, m.id, p["started_at"], p["started_at"] + CALIB_SECONDS)
                    db.execute("UPDATE sp_profile SET calibrated=1, history=? WHERE guild_id=? AND user_id=?",
                               (json.dumps([metrics]), gid, m.id))
                    calibrated_now.add(m.id)
                    report.append((m, metrics))
            db.commit()
            run_eval = force or cfg(db, gid, "sp_last_week") != week
            if run_eval:
                ef.config_set(db, gid, "sp_last_week", week)
        finally:
            db.close()

        for m, metrics in report:
            lines = "\n".join(f"{LABELS[k]} : {round(v)}" for k, v in metrics.items() if v)
            await ef._log_admin(guild, "🧭 Calibrage terminé", f"{m.mention}\n{lines or 'Aucune activité mesurée.'}")
            try:
                await m.send(f"🧭 Ta première semaine de staff sur **{guild.name}** est mesurée. "
                             f"Elle devient ton exigence personnelle :\n{lines or 'Aucune activité mesurée.'}\n"
                             f"Les évaluations commencent la semaine prochaine.")
            except discord.HTTPException:
                pass
        if not run_eval:
            return 0

        summary, moved = [], 0
        for m, r in staff:
            if m.id in calibrated_now:
                continue
            db = connect()
            try:
                p = db.execute("SELECT * FROM sp_profile WHERE guild_id=? AND user_id=?", (gid, m.id)).fetchone()
                absent = db.execute("SELECT 1 FROM sp_absence WHERE guild_id=? AND user_id=?", (gid, m.id)).fetchone()
                if not p["calibrated"] or absent or r["protected"]:
                    continue
                now_t = _now()
                values = week_metrics(db, gid, m.id, now_t - 7 * 86400, now_t)
                history = json.loads(p["history"])
                score, detail = score_week(values, history)
                action, n = decide(score, r["level"], p["low_weeks"])
                protected_now = p["protect_until"] > now_t
                history = (history + [values])[-HIST_WEEKS:]
                low = n if action == "low" else 0
                db.execute("UPDATE sp_profile SET history=?, low_weeks=?, last_score=? WHERE guild_id=? AND user_id=?",
                           (json.dumps(history), low, score, gid, m.id))
                db.commit()
                level = r["level"]
            finally:
                db.close()
            line = f"{m.mention} : **{score}/100**"
            if action == "up":
                if level < est.MAX_LEVEL:
                    target = min(level + n, est.MAX_LEVEL)
                    res = await change_level(guild, m, target, actor_text="évaluation automatique",
                                             reason=f"note {score}/100", kind="up")
                    db = connect()
                    try:
                        db.execute("UPDATE sp_profile SET protect_until=? WHERE guild_id=? AND user_id=?",
                                   (_now() + PROTECT_AFTER_UP, gid, m.id))
                        db.commit()
                    finally:
                        db.close()
                    moved += 1
                    line += f" → niveau {level} ➜ {target}"
                else:
                    rid = await create_request(guild, m, level, level + n, score, detail)
                    line += f" → demande niveau {level + n}" + ("" if rid else " (déjà en attente)")
                    if rid:
                        try:
                            await m.send(f"📨 Tu es à **{score}/100** : ta demande de rankup au niveau "
                                         f"{level + n} est envoyée aux rangs supérieurs.")
                        except discord.HTTPException:
                            pass
            elif action == "mid":
                line += " → rien"
                try:
                    await m.send(f"❄ Tu es à **{score}/100** cette semaine. Il faut **70** pour monter : "
                                 f"monte encore !")
                except discord.HTTPException:
                    pass
            elif action == "low":
                line += f" → sous 50 (semaine {n})"
                try:
                    await m.send(f"⚠️ Tu es à **{score}/100**, sous 50. Une deuxième semaine comme celle-ci "
                                 f"et tu seras derank.")
                except discord.HTTPException:
                    pass
            elif action == "down":
                if protected_now:
                    line += " → sous 50 (protégé après une montée)"
                else:
                    target = max(1, level - n)
                    await change_level(guild, m, target, actor_text="évaluation automatique",
                                       reason=f"note {score}/100 deux semaines de suite", kind="down")
                    moved += 1
                    line += f" → derank {level} ➜ {target}"
            summary.append(line)
        if summary:
            await ef._log_admin(guild, "📊 Évaluation hebdomadaire", "\n".join(summary)[:3800],
                                allowed_mentions=discord.AllowedMentions.none())
        return moved

    # ── absences ─────────────────────────────────────────────────────
    async def post_in(guild, channel_id, text):
        ch = guild.get_channel(channel_id) if channel_id else None
        if ch is not None:
            try:
                await ch.send(text, allowed_mentions=discord.AllowedMentions(users=True))
            except discord.HTTPException:
                pass

    async def end_absence(guild, user_id, why):
        db = connect()
        try:
            prepare_db(est, db)
            row = db.execute("SELECT * FROM sp_absence WHERE guild_id=? AND user_id=?", (guild.id, user_id)).fetchone()
            if row is None:
                return False
            db.execute("DELETE FROM sp_absence WHERE guild_id=? AND user_id=?", (guild.id, user_id))
            db.commit()
        finally:
            db.close()
        await post_in(guild, row["channel_id"], f"✅ <@{user_id}> est de retour. ({why})")
        return True

    async def start_absence(guild, member, channel_id, reason, seconds):
        seconds = min(seconds, ABS_MAX_DAYS * 86400)
        now_t = _now()
        db = connect()
        try:
            prepare_db(est, db)
            db.execute("INSERT OR REPLACE INTO sp_absence (guild_id, user_id, channel_id, reason, started_at, ends_at, status) "
                       "VALUES (?,?,?,?,?,?, 'active')",
                       (guild.id, member.id, channel_id, reason, now_t, now_t + seconds))
            db.commit()
        finally:
            db.close()
        await post_in(guild, channel_id,
                      f"🛌 {member.mention} est absent jusqu'au {ts(now_t + seconds)} ({ts(now_t + seconds, 'R')}).\n"
                      f"Raison : {reason or '—'}")
        return now_t + seconds

    async def absence_tick(guild):
        db = connect()
        try:
            prepare_db(est, db)
            rows = db.execute("SELECT * FROM sp_absence WHERE guild_id=?", (guild.id,)).fetchall()
        finally:
            db.close()
        now_t = _now()
        for a in rows:
            uid = a["user_id"]
            db = connect()
            try:
                pts = db.execute("SELECT COALESCE(SUM(points),0) FROM staff_activity_log WHERE guild_id=? AND user_id=? "
                                 "AND ts>=? AND kind!='quest'", (guild.id, uid, a["started_at"])).fetchone()[0]
            finally:
                db.close()
            member = guild.get_member(uid)
            if pts >= ABS_ACTIVITY_POINTS:
                if await end_absence(guild, uid, "activité détectée"):
                    if member:
                        try:
                            await member.send(f"❄ Ton absence sur **{guild.name}** est retirée : le bot a détecté "
                                              f"que tu es de nouveau actif. Tu n'es plus protégé du derank.")
                        except discord.HTTPException:
                            pass
                continue
            if a["status"] == "active" and now_t >= a["ends_at"]:
                view = discord.ui.View(timeout=None)
                view.add_item(discord.ui.Button(label="Prolonger", style=discord.ButtonStyle.primary,
                                                custom_id=f"sp:ext:{guild.id}:{uid}:ext"))
                view.add_item(discord.ui.Button(label="Je reviens", style=discord.ButtonStyle.success,
                                                custom_id=f"sp:ext:{guild.id}:{uid}:back"))
                sent = False
                if member:
                    try:
                        await member.send(f"🛌 Ton absence sur **{guild.name}** est terminée. Tu prolonges ?", view=view)
                        sent = True
                    except discord.HTTPException:
                        pass
                if not sent:
                    await post_in(guild, a["channel_id"], f"🛌 <@{uid}> : ton absence est terminée "
                                  f"(MP fermés). Réponds avec le panneau : Retour, ou Absence pour prolonger.")
                db = connect()
                try:
                    db.execute("UPDATE sp_absence SET status='asked', ask_at=? WHERE guild_id=? AND user_id=?",
                               (now_t, guild.id, uid))
                    db.commit()
                finally:
                    db.close()
            elif a["status"] == "asked" and now_t >= (a["ask_at"] or 0) + ASK_GRACE:
                db = connect()
                try:
                    db.execute("UPDATE sp_absence SET status='waiting', wait_until=? WHERE guild_id=? AND user_id=?",
                               (now_t + WAIT_EXTRA, guild.id, uid))
                    db.commit()
                finally:
                    db.close()
                if member:
                    try:
                        await member.send(f"🛌 Pas de réponse : ton absence sur **{guild.name}** est prolongée "
                                          f"de 2 semaines d'attente.")
                    except discord.HTTPException:
                        pass
            elif a["status"] == "waiting" and now_t >= (a["wait_until"] or 0):
                view = discord.ui.View(timeout=None)
                view.add_item(discord.ui.Button(label="Retirer l'absence", style=discord.ButtonStyle.danger,
                                                custom_id=f"sp:al:{guild.id}:{uid}:retire"))
                view.add_item(discord.ui.Button(label="La laisser", style=discord.ButtonStyle.secondary,
                                                custom_id=f"sp:al:{guild.id}:{uid}:keep"))
                await ef._log_admin(guild, "🛌 Absence sans réponse",
                                    f"<@{uid}> n'a pas répondu depuis plus de 2 semaines après la fin de son absence "
                                    f"(raison : {a['reason'] or '—'}).\nDécision : retirer ou laisser ?",
                                    view=view, allowed_mentions=discord.AllowedMentions.none())
                db = connect()
                try:
                    db.execute("UPDATE sp_absence SET status='alerted' WHERE guild_id=? AND user_id=?", (guild.id, uid))
                    db.commit()
                finally:
                    db.close()

    async def branch_reminders(guild):
        db = connect()
        try:
            prepare_db(est, db)
            rows = db.execute("SELECT * FROM sp_branch WHERE guild_id=? AND reminded=0 AND created_at<?",
                              (guild.id, _now() - BRANCH_REMIND)).fetchall()
            for r in rows:
                db.execute("UPDATE sp_branch SET reminded=1 WHERE guild_id=? AND user_id=?", (guild.id, r["user_id"]))
            db.commit()
        finally:
            db.close()
        for r in rows:
            m = guild.get_member(r["user_id"])
            if m:
                await send_branch_menu(guild, m, r["level"], json.loads(r["options"]))

    @tasks.loop(hours=1)
    async def staffplus_loop():
        for guild in list(bot.guilds):
            try:
                await calibrate_and_evaluate(guild)
                await absence_tick(guild)
                await branch_reminders(guild)
            except Exception as ex:
                print(f"staffplus ({guild.id}): {type(ex).__name__}: {ex}", flush=True)

    @staffplus_loop.before_loop
    async def _before_loop():
        await bot.wait_until_ready()

    @bot.listen("on_ready")
    async def _staffplus_ready():
        if state["ready"]:
            return
        state["ready"] = True
        try:
            if est.staff_derank_loop.is_running():
                est.staff_derank_loop.cancel()   # remplacé par l'évaluation personnalisée
        except Exception:
            pass
        if not staffplus_loop.is_running():
            staffplus_loop.start()

    # ── boutons, menus et fenêtres ───────────────────────────────────
    async def reply(interaction, text, **kw):
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True, **kw)
            else:
                await interaction.response.send_message(text, ephemeral=True, **kw)
        except discord.HTTPException:
            pass

    async def handle_request(interaction, req_id, act):
        db = connect()
        try:
            prepare_db(est, db)
            req = db.execute("SELECT * FROM sp_request WHERE id=?", (req_id,)).fetchone()
            if req is None or req["status"] != "pending":
                await reply(interaction, "❄ Cette demande est déjà traitée.")
                return
            guild = bot.get_guild(req["guild_id"])
            allowed = guild is not None and interaction.user.id != req["user_id"] and \
                can_decide(db, ef, guild.id, interaction.user.id, req["from_level"])
        finally:
            db.close()
        if guild is None:
            await reply(interaction, "❄ Serveur introuvable.")
            return
        if not allowed:
            await reply(interaction, "❄ Tu ne peux pas valider cette demande : seul un rang **supérieur** à celui "
                                     "du demandeur (ou le propriétaire du bot) peut décider.")
            return
        db = connect()
        try:
            db.execute("UPDATE sp_request SET status=?, decided_by=?, decided_at=? WHERE id=? AND status='pending'",
                       ("accepted" if act == "acc" else "refused", interaction.user.id, _now(), req_id))
            db.commit()
        finally:
            db.close()
        member = guild.get_member(req["user_id"])
        verdict = "✅ Acceptée" if act == "acc" else "❌ Refusée"
        try:
            await interaction.response.edit_message(
                content=f"{verdict} par <@{interaction.user.id}> — demande niveau {req['to_level']} "
                        f"de <@{req['user_id']}>", view=None)
        except discord.HTTPException:
            pass
        if act == "acc" and member is not None:
            await change_level(guild, member, req["to_level"], actor_text=f"validé par <@{interaction.user.id}>",
                               reason="demande de rankup acceptée", kind="up")
        await ef._log_general(guild, "📨 Demande de rankup",
                              f"{verdict} par <@{interaction.user.id}> : <@{req['user_id']}> "
                              f"niveau {req['from_level']} → {req['to_level']}")

    async def handle_branch(interaction, gid, uid):
        if interaction.user.id != uid:
            await reply(interaction, "❄ Ce menu n'est pas pour toi.")
            return
        guild = bot.get_guild(gid)
        member = guild.get_member(uid) if guild else None
        value = (interaction.data.get("values") or [None])[0]
        db = connect()
        try:
            prepare_db(est, db)
            pend = db.execute("SELECT * FROM sp_branch WHERE guild_id=? AND user_id=?", (gid, uid)).fetchone()
            if pend is None or member is None or value not in [o[0] for o in json.loads(pend["options"])]:
                await reply(interaction, "❄ Ce choix n'est plus disponible.")
                return
            row = est.get_points(db, gid, uid)
            on_wait = await est._assign_branch_role(db, member, pend["level"], value, row["level"], row["branch"])
            db.execute("UPDATE staff_points SET branch=?, last_change_at=? WHERE guild_id=? AND user_id=?",
                       (value, _now(), gid, uid))
            db.execute("DELETE FROM sp_branch WHERE guild_id=? AND user_id=?", (gid, uid))
            ef.log_event(db, gid, uid, "staff_branch", f"niveau {pend['level']} → {value}")
            db.commit()
            level, old_level = pend["level"], pend["old_level"]
        finally:
            db.close()
        note = " (branche pleine : rôle d'attente posé)" if on_wait else ""
        try:
            await interaction.response.edit_message(content=f"✅ Branche **{value}** choisie{note}. "
                                                            f"Je t'envoie tes commandes.", view=None)
        except discord.HTTPException:
            pass
        await ef._log_general(guild, "🏅 Branche choisie", f"{member.mention} : niveau {level}, branche **{value}**")
        await announce(guild, member, old_level, level, value)
        await send_commands(member)

    async def panel_absence(interaction):
        db = connect()
        try:
            ok = interaction.guild is not None and est.is_staff_member(db, interaction.guild.id, interaction.user)
        finally:
            db.close()
        if not ok:
            await reply(interaction, "❄ Ce panneau est réservé au staff.")
            return
        channel_id = interaction.channel_id

        async def submit(inter, reason, duration):
            seconds = parse_duration(duration)
            if seconds is None:
                await reply(inter, "❄ Durée illisible. Exemples : `3j`, `12h`, `2 semaines`.")
                return
            capped = seconds > ABS_MAX_DAYS * 86400
            end = await start_absence(inter.guild, inter.user, channel_id, reason, seconds)
            await reply(inter, f"🛌 Absence enregistrée jusqu'au {ts(end)}."
                               + (f" (limitée à {ABS_MAX_DAYS} jours)" if capped else ""))

        await interaction.response.send_modal(AbsenceModal(submit, "Déclarer une absence"))

    async def panel_return(interaction):
        db = connect()
        try:
            ok = interaction.guild is not None and est.is_staff_member(db, interaction.guild.id, interaction.user)
        finally:
            db.close()
        if not ok:
            await reply(interaction, "❄ Ce panneau est réservé au staff.")
            return
        if await end_absence(interaction.guild, interaction.user.id, "retour déclaré"):
            await reply(interaction, "✅ Retour enregistré, bon retour !")
        else:
            await reply(interaction, "❄ Tu n'es pas en absence.")

    async def handle_extend(interaction, gid, uid, act):
        if interaction.user.id != uid:
            await reply(interaction, "❄ Ce bouton n'est pas pour toi.")
            return
        guild = bot.get_guild(gid)
        if guild is None:
            await reply(interaction, "❄ Serveur introuvable.")
            return
        if act == "back":
            await end_absence(guild, uid, "retour déclaré")
            try:
                await interaction.response.edit_message(content="✅ Bon retour !", view=None)
            except discord.HTTPException:
                pass
            return

        async def submit(inter, _reason, duration):
            seconds = parse_duration(duration)
            if seconds is None:
                await reply(inter, "❄ Durée illisible. Exemples : `3j`, `12h`, `2 semaines`.")
                return
            seconds = min(seconds, ABS_MAX_DAYS * 86400)
            now_t = _now()
            db = connect()
            try:
                db.execute("UPDATE sp_absence SET status='active', ends_at=?, ask_at=NULL, wait_until=NULL "
                           "WHERE guild_id=? AND user_id=?", (now_t + seconds, gid, uid))
                db.commit()
            finally:
                db.close()
            await reply(inter, f"🛌 Absence prolongée jusqu'au {ts(now_t + seconds)}.")

        await interaction.response.send_modal(AbsenceModal(submit, "Prolonger l'absence", with_reason=False))

    async def handle_alert(interaction, gid, uid, act):
        guild = bot.get_guild(gid)
        if guild is None:
            await reply(interaction, "❄ Serveur introuvable.")
            return
        clicker = guild.get_member(interaction.user.id)
        if clicker is None or not est._is_admin_member(clicker):
            await reply(interaction, "❄ Réservé aux administrateurs.")
            return
        if act == "retire":
            await end_absence(guild, uid, "décision d'un administrateur")
            verdict = "retirée"
        else:
            db = connect()
            try:
                db.execute("UPDATE sp_absence SET status='waiting', wait_until=? WHERE guild_id=? AND user_id=?",
                           (_now() + WAIT_EXTRA, gid, uid))
                db.commit()
            finally:
                db.close()
            verdict = "laissée (nouvelle vérification dans 2 semaines)"
        try:
            await interaction.response.edit_message(
                content=f"Absence de <@{uid}> {verdict} par <@{interaction.user.id}>", view=None)
        except discord.HTTPException:
            pass

    @bot.listen("on_interaction")
    async def _staffplus_interaction(interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        cid = (interaction.data or {}).get("custom_id", "")
        if not cid.startswith("sp:"):
            return
        parts = cid.split(":")
        try:
            kind = parts[1]
            if kind == "abs":
                await panel_absence(interaction)
            elif kind == "ret":
                await panel_return(interaction)
            elif kind == "rq":
                await handle_request(interaction, int(parts[2]), parts[3])
            elif kind == "br":
                await handle_branch(interaction, int(parts[2]), int(parts[3]))
            elif kind == "ext":
                await handle_extend(interaction, int(parts[2]), int(parts[3]), parts[4])
            elif kind == "al":
                await handle_alert(interaction, int(parts[2]), int(parts[3]), parts[4])
        except Exception as ex:
            print(f"staffplus interaction {cid}: {type(ex).__name__}: {ex}", flush=True)
            await reply(interaction, "❄ Une erreur est survenue.")

    # ── commandes ────────────────────────────────────────────────────
    new_staff = {"absencepanel", "staffannounce", "staffrank", "calibrage", "staffeval"}
    extra.STAFF_COMMANDS.update(new_staff)
    ef.STAFF_COMMANDS.update(new_staff)
    try:
        extra.CATEGORIES["🏅 Staff"] = set(extra.CATEGORIES["🏅 Staff"]) | new_staff | {"mescommandes"}
    except Exception:
        pass
    for name in ("staffup", "staffdown"):
        bot.remove_command(name)

    @bot.command(name="absencepanel", help="Poster le panneau Absence / Retour (admins). [#salon]")
    async def absencepanel(ctx, channel: discord.TextChannel = None):
        if not ef.admin_check(ctx):
            await ctx.send(ef.q("no_perm"))
            return
        ch = channel or ctx.channel
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label="Absence", emoji="🛌", style=discord.ButtonStyle.primary, custom_id="sp:abs"))
        view.add_item(discord.ui.Button(label="Retour", emoji="✅", style=discord.ButtonStyle.success, custom_id="sp:ret"))
        await ch.send(embed=ef.frost_embed(
            title="🛌 Absences du staff",
            desc="• **Absence** : indique ta raison et ta durée (en privé). Tu es protégé du derank.\n"
                 "• **Retour** : tu reviens.\nSi le bot te voit actif, ton absence est retirée."), view=view)
        if ch.id != ctx.channel.id:
            await ctx.send(f"✅ Panneau posté dans {ch.mention}.")

    @bot.command(name="staffannounce", help="Salon des annonces de rankup/derank (admins). [#salon | off]")
    async def staffannounce(ctx, channel: discord.TextChannel = None, *, option: str = ""):
        if not ef.admin_check(ctx):
            await ctx.send(ef.q("no_perm"))
            return
        db = connect()
        try:
            if channel is None and option.strip().lower() == "off":
                ef.config_set(db, ctx.guild.id, "sp_announce_channel", "")
                await ctx.send("✅ Annonces de rankup/derank coupées.")
            elif channel is None:
                cid = cfg(db, ctx.guild.id, "sp_announce_channel")
                await ctx.send(f"❄ Salon d'annonces : <#{cid}>" if cid else "❄ Aucun salon d'annonces. "
                                                                          "`+staffannounce #salon`")
            else:
                ef.config_set(db, ctx.guild.id, "sp_announce_channel", str(channel.id))
                await ctx.send(f"✅ Les rankup/derank seront annoncés dans {channel.mention}.")
        finally:
            db.close()

    @bot.command(name="staffrank", help="Rôle facultatif d'un niveau au-dessus de 10 (admins). <niveau> <@rôle>")
    async def staffrank(ctx, level: int, role: discord.Role):
        if not ef.admin_check(ctx):
            await ctx.send(ef.q("no_perm"))
            return
        if level <= est.MAX_LEVEL:
            await ctx.send(f"❄ Pour les niveaux 1 à {est.MAX_LEVEL}, utilise `+rolestaff`.")
            return
        db = connect()
        try:
            prepare_db(est, db)
            db.execute("INSERT OR REPLACE INTO staff_rank_roles (guild_id, level, branch, role_id, label, cap) "
                       "VALUES (?,?,?,?,?,0)", (ctx.guild.id, level, est.DEFAULT_BRANCH, role.id, f"Niveau {level}"))
            db.commit()
        finally:
            db.close()
        await ctx.send(f"✅ Niveau **{level}** → {role.mention}.", allowed_mentions=discord.AllowedMentions.none())

    async def manual_change(ctx, member, reason, direction):
        reason = (reason or "").strip()
        if len(reason) < 5:
            await ctx.send("❄ Une raison est obligatoire (au moins 5 caractères).")
            return
        if member.id == ctx.author.id or member.bot:
            await ctx.send("❄ Tu ne peux pas faire ça sur toi-même ni sur un bot.")
            return
        db = connect()
        try:
            prepare_db(est, db)
            actor = level_of(db, ctx.guild.id, ctx.author.id)
            target = level_of(db, ctx.guild.id, member.id)
        finally:
            db.close()
        is_owner = ctx.author.id == ef.OWNER_ID
        new_level = target + 1 if direction == "up" else target - 1
        if not is_owner:
            if actor <= target:
                await ctx.send("❄ Tu ne peux gérer que les membres **sous ton rang** dans le staff.")
                return
            if direction == "up" and new_level >= actor:
                await ctx.send("❄ Tu ne peux pas monter quelqu'un jusqu'à ton propre rang ou au-dessus.")
                return
        if direction == "up" and new_level > est.MAX_LEVEL:
            await ctx.send(f"❄ Au-delà du niveau {est.MAX_LEVEL}, le rankup passe par une demande.")
            return
        if new_level < 1:
            await ctx.send("❄ Ce membre est déjà au niveau minimum (`+staffremove` pour le sortir du staff).")
            return
        res = await change_level(ctx.guild, member, new_level, actor_text=f"par {ctx.author.mention}",
                                 reason=reason, kind=direction)
        await ctx.send(f"✅ {member.mention} : niveau **{res['old']} → {res['new']}**."
                       + (" Il choisit sa branche en privé." if res["pending"] else ""),
                       allowed_mentions=discord.AllowedMentions.none())

    @bot.command(name="staffup", help="Monter un membre du staff d'un niveau, avec raison (rang supérieur). <@membre> <raison>")
    async def staffup(ctx, member: discord.Member, *, reason: str = ""):
        await manual_change(ctx, member, reason, "up")

    @bot.command(name="staffdown", help="Descendre un membre du staff d'un niveau, avec raison (rang supérieur). <@membre> <raison>")
    async def staffdown(ctx, member: discord.Member, *, reason: str = ""):
        await manual_change(ctx, member, reason, "down")

    @bot.command(name="calibrage", help="Voir ou relancer le calibrage d'un membre du staff (admins). <@membre> [reset]")
    async def calibrage(ctx, member: discord.Member, option: str = ""):
        if not ef.admin_check(ctx):
            await ctx.send(ef.q("no_perm"))
            return
        db = connect()
        try:
            prepare_db(est, db)
            if option.lower() == "reset":
                db.execute("INSERT OR REPLACE INTO sp_profile (guild_id, user_id, started_at) VALUES (?,?,?)",
                           (ctx.guild.id, member.id, _now()))
                db.commit()
                await ctx.send(f"✅ Calibrage de {member.mention} relancé pour 7 jours.",
                               allowed_mentions=discord.AllowedMentions.none())
                return
            p = db.execute("SELECT * FROM sp_profile WHERE guild_id=? AND user_id=?", (ctx.guild.id, member.id)).fetchone()
        finally:
            db.close()
        if p is None:
            await ctx.send("❄ Aucun profil pour ce membre (pas encore vu dans le staff).")
            return
        if not p["calibrated"]:
            await ctx.send(f"🧭 Calibrage en cours, fin {ts(p['started_at'] + CALIB_SECONDS, 'R')}.")
            return
        base = baseline_of(json.loads(p["history"]))
        lines = "\n".join(f"{LABELS[k]} : {round(v)}" for k, v in base.items() if v)
        await ctx.send(embed=ef.frost_embed(
            title=f"🧭 Exigence de {member.display_name}",
            desc=f"{lines or 'Aucune activité mesurée.'}\nDernière note : **{p['last_score'] if p['last_score'] is not None else '—'}**/100"))

    @bot.command(name="staffeval", help="Lancer l'évaluation hebdomadaire maintenant (propriétaire du bot).")
    async def staffeval(ctx):
        if ctx.author.id != ef.OWNER_ID:
            await ctx.send(ef.q("no_perm"))
            return
        moved = await calibrate_and_evaluate(ctx.guild, force=True)
        await ctx.send(f"✅ Évaluation lancée : **{moved}** changement(s) de niveau.")

    @bot.command(name="mescommandes", help="Tes commandes selon tes permissions, en message privé.")
    async def mescommandes(ctx):
        if ctx.guild is None:
            return
        if await send_commands(ctx.author):
            await ctx.send("📬 Je t'ai envoyé la liste de tes commandes en privé.")
        else:
            await ctx.send("❄ Je ne peux pas t'écrire en privé : ouvre tes MP pour ce serveur.")

    # exposé pour les tests
    extra._staffplus = {
        "change_level": change_level, "create_request": create_request,
        "calibrate_and_evaluate": calibrate_and_evaluate, "absence_tick": absence_tick,
        "start_absence": start_absence, "end_absence": end_absence, "handle_request": handle_request,
        "handle_branch": handle_branch, "handle_alert": handle_alert, "handle_extend": handle_extend,
        "interaction": _staffplus_interaction, "commands_text": commands_text,
        "branch_reminders": branch_reminders,
    }
