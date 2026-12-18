"""Suivi des invitations : journal, invitations valides, liens à usage unique, redémarrages.

Remplace l'ancien suivi (qui ne comptait que +1 par arrivée, sans journal).

COMMANDES
  +setinvitelog #salon | off   salon du journal (arrivées et départs).
  !invites [@membre]            invitations valides, total et départs.
  !topinvites                   classement des inviteurs (invitations valides).

CE QUI CHANGE
  • Journal : à chaque arrivée, qui a rejoint, qui l'a invité, avec quel lien, et le
    total valide de l'inviteur. À chaque départ, « X a quitté (invité par Y) ».
  • Le bot retient QUI a invité QUI : quand un invité quitte, l'invitation n'est plus valide.
  • Un lien à usage unique (supprimé par Discord après usage) est attribué quand c'est
    le seul candidat possible. En cas de doute, l'inviteur est « inconnu » : jamais de
    mauvaise attribution.
  • L'état des liens est enregistré dans la base : un redémarrage ne perd rien, et les
    arrivées survenues quand le bot était hors ligne sont signalées « inviteur inconnu ».
  • Sans la permission « Gérer le serveur », le bot prévient dans le salon du journal.
  • Les anciens totaux (avant ce suivi) sont conservés comme base.
"""
from __future__ import annotations

import asyncio
import time

import discord

PENDING_TTL = 20
WARN_EVERY = 6 * 3600


# ── détection (fonction pure, testée seule) ──────────────────────────
def snapshot_of(invites, vanity=None) -> dict:
    snap = {}
    for inv in invites:
        code = getattr(inv, "code", None)
        if not code:
            continue
        inviter = getattr(inv, "inviter", None)
        snap[code] = {"uses": max(0, int(inv.uses or 0)), "max_uses": max(0, int(inv.max_uses or 0)),
                      "inviter_id": inviter.id if inviter is not None else 0}
    if vanity is not None and getattr(vanity, "code", None):
        snap["vanity:" + vanity.code] = {"uses": max(0, int(vanity.uses or 0)), "max_uses": 0, "inviter_id": 0}
    return snap


def candidates(prev: dict, cur: dict) -> list[tuple[int, str, int]]:
    """Liens utilisés depuis le dernier relevé : (augmentation, code, inviteur)."""
    found = []
    for code, c in cur.items():
        p = prev.get(code)
        inc = c["uses"] - (p["uses"] if p else 0)
        if inc > 0:
            found.append((inc, code, c["inviter_id"]))
    for code, p in prev.items():                       # lien à usage limité épuisé puis supprimé
        if code not in cur and p["max_uses"] > 0 and p["uses"] + 1 >= p["max_uses"]:
            found.append((1, code, p["inviter_id"]))
    return found


def detect(prev: dict, cur: dict):
    """Le lien utilisé, ou None si inconnu / ambigu. Renvoie (augmentation, code, inviteur)."""
    found = candidates(prev, cur)
    if not found:
        return None
    biggest = max(f[0] for f in found)
    best = [f for f in found if f[0] == biggest]
    return best[0] if len(best) == 1 else None


# ── base de données ──────────────────────────────────────────────────
def prepare_db(db) -> None:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS inv_cache (
        guild_id INTEGER NOT NULL, code TEXT NOT NULL, uses INTEGER NOT NULL,
        max_uses INTEGER NOT NULL DEFAULT 0, inviter_id INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, code)
    );
    CREATE TABLE IF NOT EXISTS inv_members (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, inviter_id INTEGER NOT NULL DEFAULT 0,
        code TEXT, joined_at INTEGER NOT NULL, left_at INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_inv_members_inviter ON inv_members (guild_id, inviter_id);
    CREATE INDEX IF NOT EXISTS idx_inv_members_user ON inv_members (guild_id, user_id);
    """)
    db.commit()


def load_snapshot(db, guild_id: int):
    rows = db.execute("SELECT code, uses, max_uses, inviter_id FROM inv_cache WHERE guild_id=?", (guild_id,)).fetchall()
    if not rows:
        return None
    return {r["code"]: {"uses": r["uses"], "max_uses": r["max_uses"], "inviter_id": r["inviter_id"]} for r in rows}


def save_snapshot(db, guild_id: int, snap: dict) -> None:
    db.execute("DELETE FROM inv_cache WHERE guild_id=?", (guild_id,))
    db.executemany("INSERT INTO inv_cache (guild_id, code, uses, max_uses, inviter_id) VALUES (?,?,?,?,?)",
                   [(guild_id, c, v["uses"], v["max_uses"], v["inviter_id"]) for c, v in snap.items()])
    db.commit()


def counts(db, guild_id: int, user_id: int) -> dict:
    legacy = db.execute("SELECT total FROM invites WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchone()
    legacy = legacy[0] if legacy else 0
    total = db.execute("SELECT COUNT(*) FROM inv_members WHERE guild_id=? AND inviter_id=?", (guild_id, user_id)).fetchone()[0]
    left = db.execute("SELECT COUNT(*) FROM inv_members WHERE guild_id=? AND inviter_id=? AND left_at IS NOT NULL",
                      (guild_id, user_id)).fetchone()[0]
    return {"legacy": legacy, "total": legacy + total, "left": left, "valid": legacy + total - left}


# ── branchement sur le bot ───────────────────────────────────────────
def apply(extra) -> None:
    ef = extra.ef
    bot = extra.bot
    connect = extra.connect

    cache: dict[int, dict] = {}
    locks: dict[int, asyncio.Lock] = {}
    pending: dict[int, list] = {}
    warned: dict[int, float] = {}

    # l'ancien suivi est remplacé
    for fn, event in ((ef._track_invite_join, "on_member_join"),
                      (ef._on_guild_join_cache_invites, "on_guild_join"),
                      (ef._on_guild_remove_clear_invites, "on_guild_remove")):
        try:
            bot.remove_listener(fn, event)
        except Exception:
            pass

    def log_channel(guild):
        db = connect()
        try:
            cid = ef.config_get(db, guild.id, "inv_log_channel")
        finally:
            db.close()
        return guild.get_channel(int(cid)) if cid and cid != "off" else None

    async def post(guild, embed):
        ch = log_channel(guild)
        if ch is not None:
            try:
                await ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    async def warn_permission(guild, error):
        if time.time() - warned.get(guild.id, 0) < WARN_EVERY:
            return
        warned[guild.id] = time.time()
        await post(guild, ef.frost_embed(
            title="⚠️ Suivi des invitations impossible",
            desc="Je ne peux pas lire les invitations du serveur. Donne-moi la permission "
                 f"**Gérer le serveur**.\n`{error}`", color=ef.RED))

    async def fetch(guild):
        """Relevé actuel (liens + lien personnalisé). Lève Forbidden sans permission."""
        invites = await guild.invites()
        vanity = None
        if "VANITY_URL" in getattr(guild, "features", ()):
            try:
                vanity = await guild.vanity_invite()
            except discord.HTTPException:
                vanity = None
        return snapshot_of(invites, vanity)

    async def prime(guild):
        """Relevé de départ ; signale les arrivées survenues quand le bot était hors ligne."""
        lock = locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            try:
                current = await fetch(guild)
            except discord.HTTPException as error:
                await warn_permission(guild, error)
                return
            db = connect()
            try:
                prepare_db(db)
                previous = cache.get(guild.id) or load_snapshot(db, guild.id)
                missed = sum(c[0] for c in candidates(previous, current)) if previous is not None else 0
                cache[guild.id] = current
                save_snapshot(db, guild.id, current)
            finally:
                db.close()
        if missed:
            await post(guild, ef.frost_embed(
                title="📥 Arrivées pendant mon absence",
                desc=f"**{missed}** arrivée(s) pendant que le bot était hors ligne : inviteur **inconnu** "
                     f"(je préfère ne pas deviner).", color=ef.ICE))

    def take_pending(guild_id):
        queue = pending.get(guild_id, [])
        now = time.monotonic()
        queue[:] = [e for e in queue if e["expires"] > now]
        for i, entry in enumerate(queue):
            entry["remaining"] -= 1
            result = (entry["inviter_id"], entry["code"])
            if entry["remaining"] <= 0:
                queue.pop(i)
            return result
        return None

    async def on_join(member):
        guild = member.guild
        if member.bot:
            await post(guild, ef.frost_embed(title="🤖 Bot ajouté", desc=f"{member.mention} a été ajouté au serveur.",
                                             color=ef.ICE))
            return
        lock = locks.setdefault(guild.id, asyncio.Lock())
        await asyncio.sleep(0.5)                       # laisse à Discord le temps de mettre à jour les compteurs
        inviter_id, code, kind = 0, None, "unknown"
        async with lock:
            try:
                current = await fetch(guild)
            except discord.HTTPException as error:
                await warn_permission(guild, error)
                current = None
            if current is not None:
                previous = cache.get(guild.id)
                if previous is not None:
                    found = detect(previous, current)
                    if found:
                        inc, code, inviter_id = found
                        kind = "vanity" if code.startswith("vanity:") else "invite"
                        if inc > 1:
                            pending.setdefault(guild.id, []).append(
                                {"inviter_id": inviter_id, "code": code, "remaining": inc - 1,
                                 "expires": time.monotonic() + PENDING_TTL})
                    else:
                        queued = take_pending(guild.id)
                        if queued:
                            inviter_id, code = queued
                            kind = "vanity" if str(code).startswith("vanity:") else "invite"
                cache[guild.id] = current
                db = connect()
                try:
                    prepare_db(db)
                    save_snapshot(db, guild.id, current)
                finally:
                    db.close()
            db = connect()
            try:
                prepare_db(db)
                db.execute("INSERT INTO inv_members (guild_id, user_id, inviter_id, code, joined_at) VALUES (?,?,?,?,?)",
                           (guild.id, member.id, inviter_id, code, int(time.time())))
                if inviter_id:
                    ef.log_event(db, guild.id, inviter_id, "invite", member.id)
                db.commit()
                valid = counts(db, guild.id, inviter_id)["valid"] if inviter_id else None
            finally:
                db.close()
        shown = code.replace("vanity:", "") if code else None
        if kind == "vanity":
            by = f"le **lien personnalisé** du serveur (`{shown}`)"
        elif inviter_id:
            by = f"<@{inviter_id}> · lien `{shown}`\n💌 <@{inviter_id}> a maintenant **{valid}** invitation(s) valide(s)."
        else:
            by = "**inviteur inconnu** (je ne devine pas)"
        created = f"\nCompte créé <t:{int(member.created_at.timestamp())}:R>" if getattr(member, "created_at", None) else ""
        await post(guild, ef.frost_embed(title="📥 Nouveau membre",
                                         desc=f"{member.mention} a rejoint le serveur.\n**Invité par :** {by}{created}",
                                         color=ef.ICE))

    async def on_leave(member):
        if member.bot:
            return
        guild = member.guild
        db = connect()
        try:
            prepare_db(db)
            row = db.execute("SELECT id, inviter_id FROM inv_members WHERE guild_id=? AND user_id=? AND left_at IS NULL "
                             "ORDER BY id DESC LIMIT 1", (guild.id, member.id)).fetchone()
            if row is None:
                return
            db.execute("UPDATE inv_members SET left_at=? WHERE id=?", (int(time.time()), row["id"]))
            db.commit()
            inviter_id = row["inviter_id"]
            valid = counts(db, guild.id, inviter_id)["valid"] if inviter_id else None
        finally:
            db.close()
        by = (f"<@{inviter_id}> — il lui reste **{valid}** invitation(s) valide(s)" if inviter_id
              else "inviteur inconnu")
        await post(guild, ef.frost_embed(title="📤 Départ", desc=f"**{member}** a quitté le serveur.\n"
                                                              f"**Invité par :** {by}", color=ef.RED))

    bot.add_listener(on_join, "on_member_join")
    bot.add_listener(on_leave, "on_member_remove")

    async def on_guild_join(guild):
        await prime(guild)

    def on_guild_remove_sync(guild):
        cache.pop(guild.id, None)
        pending.pop(guild.id, None)
        locks.pop(guild.id, None)

    async def on_guild_remove(guild):
        on_guild_remove_sync(guild)

    bot.add_listener(on_guild_join, "on_guild_join")
    bot.add_listener(on_guild_remove, "on_guild_remove")

    async def on_ready_prime():
        for guild in bot.guilds:
            await prime(guild)

    bot.add_listener(on_ready_prime, "on_ready")

    # ── commandes ────────────────────────────────────────────────────
    extra.STAFF_COMMANDS.add("setinvitelog")
    ef.STAFF_COMMANDS.add("setinvitelog")
    try:
        for cat in extra.CATEGORIES:
            if "Serveur" in cat or "Divers" in cat:
                extra.CATEGORIES[cat] = set(extra.CATEGORIES[cat]) | {"setinvitelog"}
                break
    except Exception:
        pass
    for name in ("invites", "topinvites"):
        bot.remove_command(name)

    @bot.command(name="setinvitelog", help="Salon du journal des invitations (admins). [#salon | off]")
    async def setinvitelog(ctx, channel: discord.TextChannel = None, *, option: str = ""):
        if not ef.admin_check(ctx):
            await ctx.send(ef.q("no_perm"))
            return
        db = connect()
        try:
            if channel is None and option.strip().lower() == "off":
                ef.config_set(db, ctx.guild.id, "inv_log_channel", "off")
                await ctx.send("✅ Journal des invitations coupé.")
            elif channel is None:
                ch = log_channel(ctx.guild)
                await ctx.send(f"❄ Journal des invitations : {ch.mention}" if ch else
                               "❄ Aucun journal. `+setinvitelog #salon`")
            else:
                ef.config_set(db, ctx.guild.id, "inv_log_channel", str(channel.id))
                await ctx.send(f"✅ Journal des invitations dans {channel.mention}.")
        finally:
            db.close()
        if channel is not None:
            await prime(ctx.guild)

    @bot.command(name="invites", help="Tes invitations (ou celles d'un membre). [@membre]")
    async def invites_cmd(ctx, member: discord.Member = None):
        if ctx.guild is None:
            return
        target = member or ctx.author
        db = connect()
        try:
            prepare_db(db)
            c = counts(db, ctx.guild.id, target.id)
        finally:
            db.close()
        old = f"\n🗂️ Dont **{c['legacy']}** avant le nouveau suivi." if c["legacy"] else ""
        await ctx.send(embed=ef.frost_embed(
            title=f"💌 Invitations de {target.display_name}",
            desc=f"✅ Valides : **{c['valid']}**\n📥 Au total : **{c['total']}**\n📤 Partis : **{c['left']}**{old}",
            color=ef.ICE))

    @bot.command(name="topinvites", help="Top 10 des inviteurs (invitations valides).")
    async def topinvites_cmd(ctx):
        if ctx.guild is None:
            return
        db = connect()
        try:
            prepare_db(db)
            ids = {r[0] for r in db.execute("SELECT DISTINCT inviter_id FROM inv_members WHERE guild_id=? AND inviter_id!=0",
                                            (ctx.guild.id,)).fetchall()}
            ids |= {r[0] for r in db.execute("SELECT user_id FROM invites WHERE guild_id=? AND user_id!=0",
                                             (ctx.guild.id,)).fetchall()}
            ranking = sorted(((counts(db, ctx.guild.id, i)["valid"], i) for i in ids), reverse=True)
            ranking = [(v, i) for v, i in ranking if v > 0][:10]
        finally:
            db.close()
        if not ranking:
            await ctx.send("❄ Personne n'a encore invité. Le vide est vaste.")
            return
        medals = ["🥇", "🥈", "🥉"]
        lines = [f"{medals[i] if i < 3 else f'**{i + 1}.**'} <@{uid}> — 💌 **{v}**" for i, (v, uid) in enumerate(ranking)]
        await ctx.send(embed=ef.frost_embed(title="💌 Top invitations", desc="\n".join(lines), color=ef.ICE),
                       allowed_mentions=discord.AllowedMentions.none())

    extra._invites = {"on_join": on_join, "on_leave": on_leave, "prime": prime, "cache": cache}
