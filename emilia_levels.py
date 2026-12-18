"""Niveaux des membres : paliers, BOX, salon dédié et carte image.

COMMANDES
  +lvlchannel #salon | off      salon des messages de niveau. SANS SALON, LE SYSTÈME EST BLOQUÉ
                                 (aucun XP, aucun niveau, aucun rôle, aucune BOX).
  +lvlcap <niveau> @rôle [box N]  rôle donné à ce niveau (et BOX en option).
  +lvlcap list | +lvlcap remove <niveau>
  !level [@membre]  (!rank, !niveau)   carte de niveau (marche même si le système est bloqué).
  !lvltop  (!classement)                 classement des niveaux du serveur.

RÈGLES
  • Les rôles de niveau se cumulent et sont rattrapés si un palier est sauté.
  • Une BOX de palier n'est donnée qu'une fois par membre et par palier.
  • Les BOX utilisent la table de l'économie (w.ecoset box_table) ; si elle n'est pas
    configurée, le rôle est donné mais pas la BOX, et les admins sont prévenus.
  • XP : 5 à 14 par message, au plus une fois par XP_COOLDOWN_SECONDS (60 s par défaut).
  • Le message de niveau mentionne le membre dans le salon choisi, avec sa carte.
  • Si le salon est supprimé ou inaccessible, le système se bloque de nouveau.
"""
from __future__ import annotations

import asyncio
import io
import os
import random
import time

import discord
from discord.ext import commands

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:   # Pillow absent : le bot reste utilisable avec un encadré texte
    Image = ImageDraw = ImageFont = None

FONT_CANDIDATES = (
    "assets/font.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
)
DANGEROUS = ("administrator", "manage_guild", "manage_roles", "manage_channels", "ban_members",
             "kick_members", "manage_webhooks", "mention_everyone", "moderate_members")
MAX_BOX_PER_CAP = 5


# ── calculs de niveau ────────────────────────────────────────────────
def threshold(level: int) -> int:
    """XP total pour QUITTER le niveau `level` (même formule que l'ancien système)."""
    return 100 * level * (level + 1) // 2


def progress(level: int, xp: int):
    """(XP gagnés dans le niveau, XP nécessaires pour le niveau suivant)."""
    start = threshold(level - 1) if level >= 1 else 0
    return max(0, xp - start), threshold(level) - start


# ── carte image ──────────────────────────────────────────────────────
def _font(size: int):
    if ImageFont is None:
        return None
    for path in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size)
    except Exception:
        return ImageFont.load_default()


def _fit(draw, text, font, max_w):
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


def make_card(name: str, avatar_png: bytes | None, level: int, xp: int, rank: int,
              headline: str = "NIVEAU") -> bytes:
    """Carte 900×280 façon « rang » : photo ronde, niveau, rang, barre d'XP."""
    W, H = 900, 280
    bg = None
    if os.path.exists("assets/level_bg.png"):
        try:
            bg = Image.open("assets/level_bg.png").convert("RGB")
            scale = max(W / bg.width, H / bg.height)
            bg = bg.resize((int(bg.width * scale), int(bg.height * scale)))
            bg = bg.crop((0, 0, W, H))
        except Exception:
            bg = None
    if bg is None:
        bg = Image.new("RGB", (W, H))
        d = ImageDraw.Draw(bg)
        for y in range(H):
            t = y / H
            d.line([(0, y), (W, y)], fill=(int(14 + 20 * t), int(28 + 40 * t), int(58 + 70 * t)))
    img = bg.convert("RGBA")
    panel = Image.new("RGBA", (W - 40, H - 40), (0, 0, 0, 0))
    ImageDraw.Draw(panel).rounded_rectangle((0, 0, W - 41, H - 41), 26, fill=(10, 18, 36, 170))
    img.alpha_composite(panel, (20, 20))
    draw = ImageDraw.Draw(img)

    # photo ronde
    size = 180
    ax, ay = 50, 50
    if avatar_png:
        try:
            av = Image.open(io.BytesIO(avatar_png)).convert("RGBA").resize((size, size))
        except Exception:
            av = None
    else:
        av = None
    if av is None:
        av = Image.new("RGBA", (size, size), (70, 100, 160, 255))
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    mask = mask.resize((size, size), Image.LANCZOS)
    draw.ellipse((ax - 5, ay - 5, ax + size + 5, ay + size + 5), fill=(120, 190, 255, 255))
    img.paste(av, (ax, ay), mask)

    # textes
    x0, x1 = 270, W - 50
    f_name, f_mid, f_small = _font(40), _font(38), _font(26)
    draw.text((x1, 40), f"#{rank}", font=f_mid, fill=(200, 220, 245, 255), anchor="ra")
    draw.text((x0, 38), _fit(draw, name, f_name, x1 - x0 - 140), font=f_name, fill=(255, 255, 255, 255))
    title, size = f"{headline} {level}", 64
    f_big = _font(size)
    while size > 30 and draw.textlength(title, font=f_big) > x1 - x0:
        size -= 4
        f_big = _font(size)
    draw.text((x0, 92), title, font=f_big, fill=(140, 205, 255, 255))

    # barre d'XP
    have, need = progress(level, xp)
    ratio = 0 if need <= 0 else max(0.0, min(1.0, have / need))
    draw.text((x0, 170), f"{have:,} / {need:,} XP".replace(",", " "), font=f_small, fill=(230, 240, 255, 255))
    draw.text((x1, 170), f"Total : {xp:,} XP".replace(",", " "), font=f_small, fill=(170, 190, 220, 255), anchor="ra")
    by0, by1 = 208, 240
    draw.rounded_rectangle((x0, by0, x1, by1), 16, fill=(40, 55, 90, 255))
    if ratio > 0:
        draw.rounded_rectangle((x0, by0, x0 + max(32, int((x1 - x0) * ratio)), by1), 16, fill=(95, 180, 255, 255))

    out = io.BytesIO()
    img.convert("RGB").save(out, "PNG")
    return out.getvalue()


# ── base de données ──────────────────────────────────────────────────
def prepare_db(db) -> None:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS lvl_caps (
        guild_id INTEGER NOT NULL, level INTEGER NOT NULL,
        role_id INTEGER NOT NULL, box INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, level)
    );
    CREATE TABLE IF NOT EXISTS lvl_claims (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, level INTEGER NOT NULL,
        claimed_at INTEGER NOT NULL, PRIMARY KEY (guild_id, user_id, level)
    );
    """)
    db.commit()


def rank_of(db, guild_id: int, level: int, xp: int) -> int:
    return db.execute("SELECT COUNT(*) FROM users WHERE guild_id=? AND (xp>? OR (xp=? AND level>?))",
                      (guild_id, xp, xp, level)).fetchone()[0] + 1


# ── branchement sur le bot ───────────────────────────────────────────
def apply(extra) -> None:
    ef = extra.ef
    bot = extra.bot
    connect = extra.connect
    last_gain: dict[tuple[int, int], float] = {}
    warned: dict[int, float] = {}

    def lvl_channel(guild):
        """Salon des messages de niveau, ou None (= système bloqué)."""
        db = connect()
        try:
            cid = ef.config_get(db, guild.id, "lvl_channel")
        finally:
            db.close()
        if not cid or cid == "off":
            return None
        ch = guild.get_channel(int(cid))
        if ch is None or not ch.permissions_for(guild.me).send_messages:
            return None
        return ch

    async def warn_blocked(guild):
        if time.time() - warned.get(guild.id, 0) < 6 * 3600:
            return
        warned[guild.id] = time.time()
        try:
            await ef._log_admin(guild, "⚠️ Niveaux bloqués",
                                "Le salon des niveaux est introuvable ou inaccessible : plus aucun XP n'est donné. "
                                "Choisis-en un avec `+lvlchannel #salon`.")
        except Exception:
            pass

    async def avatar_bytes(member):
        try:
            return await member.display_avatar.replace(size=256, format="png").read()
        except Exception:
            return None

    async def card_file(member, level, xp, rank, headline="NIVEAU"):
        if Image is None:
            return None
        png = await asyncio.to_thread(make_card, member.display_name, await avatar_bytes(member),
                                      level, xp, rank, headline)
        return discord.File(io.BytesIO(png), filename="niveau.png")

    # ── gain d'XP et paliers ─────────────────────────────────────────
    async def grant_roles(guild, member, level):
        db = connect()
        try:
            prepare_db(db)
            caps = db.execute("SELECT level, role_id FROM lvl_caps WHERE guild_id=? AND level<=? ORDER BY level",
                              (guild.id, level)).fetchall()
        finally:
            db.close()
        given = []
        for cap in caps:
            role = guild.get_role(cap["role_id"])
            if role is None or role in member.roles:
                continue
            try:
                await member.add_roles(role, reason=f"niveau {cap['level']}")
                given.append(role)
            except discord.HTTPException:
                pass
        return given

    def give_boxes(db, guild_id, user_id, count):
        from economy_v2 import cogs as eco_cogs
        from economy_v2 import params as eco_params
        from economy_v2 import service
        if service.box_table_ready(db, guild_id):
            return None
        out = []
        for _ in range(count):
            with service.transaction(db):
                reward = service.roll_table(eco_params.get(db, guild_id, "box_table"), random)
                out.append(service._apply_reward(db, guild_id, user_id, reward, int(time.time()), "box_level"))
        return out, [eco_cogs.reward_text(db, r) for r in out]

    async def level_up(guild, member, old_level, new_level, xp, channel):
        db = connect()
        try:
            prepare_db(db)
            caps = db.execute("SELECT level, role_id, box FROM lvl_caps WHERE guild_id=? AND level>? AND level<=? "
                              "ORDER BY level", (guild.id, old_level, new_level)).fetchall()
            box_lines, card_codes, box_missing = [], [], False
            for cap in caps:
                if cap["box"] <= 0:
                    continue
                if db.execute("SELECT 1 FROM lvl_claims WHERE guild_id=? AND user_id=? AND level=?",
                              (guild.id, member.id, cap["level"])).fetchone():
                    continue
                res = give_boxes(db, guild.id, member.id, cap["box"])
                if res is None:
                    box_missing = True
                    continue
                results, texts = res
                db.execute("INSERT OR IGNORE INTO lvl_claims (guild_id, user_id, level, claimed_at) VALUES (?,?,?,?)",
                           (guild.id, member.id, cap["level"], int(time.time())))
                db.commit()
                box_lines += texts
                card_codes += [r["code"] for r in results if r.get("type") == "card"]
            rank = rank_of(db, guild.id, new_level, xp)
        finally:
            db.close()
        roles = await grant_roles(guild, member, new_level)
        lines = [f"🎉 {member.mention} passe **niveau {new_level}** !"]
        if roles:
            lines.append("🎖️ Rôle : " + " ".join(r.mention for r in roles))
        if box_lines:
            lines.append("🎁 BOX : " + " · ".join(box_lines))
        if box_missing:
            await ef._log_admin(guild, "⚠️ BOX de palier non donnée",
                                f"{member.mention} a atteint un palier avec BOX, mais la table `box_table` de "
                                f"l'économie n'est pas configurée (`w.ecoset`).")
        file = await card_file(member, new_level, xp, rank, "NIVEAU ATTEINT")
        kw = {"file": file} if file else {}
        try:
            await channel.send("\n".join(lines), allowed_mentions=discord.AllowedMentions(users=True, roles=False), **kw)
        except discord.HTTPException:
            pass
        for code in card_codes:
            try:
                await member.send(f"🎴 Carte spéciale gagnée sur **{guild.name}** : `{code}`")
            except discord.HTTPException:
                pass

    async def handle_xp(message):
        guild, member = message.guild, message.author
        channel = lvl_channel(guild)
        if channel is None:
            db = connect()
            try:
                configured = ef.config_get(db, guild.id, "lvl_channel")
            finally:
                db.close()
            if configured and configured != "off":
                await warn_blocked(guild)
            return                                   # système bloqué
        key = (guild.id, member.id)
        now = time.time()
        if now - last_gain.get(key, 0) < ef.XP_COOLDOWN:
            return
        last_gain[key] = now
        db = connect()
        try:
            u = ef.get_user(db, guild.id, member.id)
            new_xp = u["xp"] + random.randint(5, 14)
            new_level = u["level"]
            while new_xp >= ef.xp_for_level(new_level):
                new_level += 1
            ef.update_user(db, guild.id, member.id, xp=new_xp, level=new_level)
            old_level = u["level"]
        finally:
            db.close()
        if new_level > old_level:
            await level_up(guild, member, old_level, new_level, new_xp, channel)

    async def on_message(message):
        if message.author.bot or not message.guild:
            return
        try:
            await handle_xp(message)
        except Exception as ex:
            print(f"niveaux: {type(ex).__name__}: {ex}", flush=True)
        await ef.autosuivi_relay(message)
        await bot.process_commands(message)
        ctx = await bot.get_context(message)
        if getattr(ctx, "_emilia_cancelled", False):
            try:
                typing = getattr(ctx, "_emilia_typing", None)
                if typing:
                    await typing.__aexit__(None, None, None)
            except Exception:
                pass

    bot.event(on_message)          # remplace l'ancien on_message (XP intégré, sans salon ni délai)

    # ── commandes ────────────────────────────────────────────────────
    cmds = {"lvlcap", "lvlchannel"}
    extra.STAFF_COMMANDS.update(cmds)
    ef.STAFF_COMMANDS.update(cmds)
    try:
        extra.CATEGORIES["📈 Progression"] = set(extra.CATEGORIES["📈 Progression"]) | cmds | {"level", "lvltop"}
    except Exception:
        pass
    bot.all_commands.pop("level", None)               # l'alias « level » de !profil laisse la place
    prof = bot.get_command("profil")
    if prof is not None:
        prof.aliases = [a for a in prof.aliases if a != "level"]

    @bot.command(name="lvlchannel", help="Salon des niveaux ; sans salon, le système est bloqué (admins). [#salon | off]")
    async def lvlchannel(ctx, channel: discord.TextChannel = None, *, option: str = ""):
        if not ef.admin_check(ctx):
            await ctx.send(ef.q("no_perm"))
            return
        db = connect()
        try:
            if channel is None and option.strip().lower() == "off":
                ef.config_set(db, ctx.guild.id, "lvl_channel", "off")
                await ctx.send("🔒 Système de niveaux **bloqué** : plus aucun XP ni niveau.")
            elif channel is None:
                ch = lvl_channel(ctx.guild)
                if ch is None:
                    await ctx.send("🔒 Système de niveaux **bloqué** : choisis un salon avec `+lvlchannel #salon`.")
                else:
                    await ctx.send(f"✅ Niveaux actifs. Messages dans {ch.mention}.")
            else:
                if not channel.permissions_for(ctx.guild.me).send_messages:
                    await ctx.send("❄ Je ne peux pas écrire dans ce salon.")
                    return
                ef.config_set(db, ctx.guild.id, "lvl_channel", str(channel.id))
                warned.pop(ctx.guild.id, None)
                await ctx.send(f"✅ Niveaux **activés**. Les montées de niveau seront annoncées dans {channel.mention}.")
        finally:
            db.close()

    async def cap_list(ctx):
        db = connect()
        try:
            prepare_db(db)
            rows = db.execute("SELECT level, role_id, box FROM lvl_caps WHERE guild_id=? ORDER BY level",
                              (ctx.guild.id,)).fetchall()
        finally:
            db.close()
        if not rows:
            await ctx.send("❄ Aucun palier. `+lvlcap <niveau> @rôle [box N]`")
            return
        lines = [f"Niveau **{r['level']}** → <@&{r['role_id']}>" + (f" + **{r['box']} BOX**" if r["box"] else "")
                 for r in rows]
        await ctx.send(embed=ef.frost_embed(title="🎖️ Paliers de niveau", desc="\n".join(lines)),
                       allowed_mentions=discord.AllowedMentions.none())

    @bot.command(name="lvlcap", help="Rôle (et BOX) donnés à un niveau (admins). <niveau> <@rôle> [box N] | list | remove <niveau>")
    async def lvlcap(ctx, first: str = "", *args: str):
        if not ef.admin_check(ctx):
            await ctx.send(ef.q("no_perm"))
            return
        first = first.lower()
        if first in ("", "list"):
            await cap_list(ctx)
            return
        if first == "remove":
            if not args or not args[0].isdigit():
                await ctx.send("❄ `+lvlcap remove <niveau>`")
                return
            db = connect()
            try:
                prepare_db(db)
                cur = db.execute("DELETE FROM lvl_caps WHERE guild_id=? AND level=?", (ctx.guild.id, int(args[0])))
                db.commit()
            finally:
                db.close()
            await ctx.send("✅ Palier supprimé." if cur.rowcount else "❄ Aucun palier à ce niveau.")
            return
        if not first.isdigit() or not args:
            await ctx.send("❄ Utilisation : `+lvlcap <niveau> @rôle [box N]`")
            return
        level = int(first)
        if not 1 <= level <= 1000:
            await ctx.send("❄ Choisis un niveau entre 1 et 1000.")
            return
        try:
            role = await commands.RoleConverter().convert(ctx, args[0])
        except commands.BadArgument:
            await ctx.send("❄ Rôle introuvable.")
            return
        box = 0
        rest = [a.lower() for a in args[1:]]
        if rest:
            if rest[0] != "box" or len(rest) < 2 or not rest[1].isdigit() or not 0 <= int(rest[1]) <= MAX_BOX_PER_CAP:
                await ctx.send(f"❄ Option invalide : `box N` avec N de 0 à {MAX_BOX_PER_CAP}.")
                return
            box = int(rest[1])
        if role.is_default() or role.managed:
            await ctx.send("❄ Ce rôle ne peut pas être donné automatiquement.")
            return
        if role >= ctx.guild.me.top_role:
            await ctx.send("❄ Ce rôle est au-dessus du mien : je ne pourrai pas le donner. Remonte mon rôle.")
            return
        bad = [p for p in DANGEROUS if getattr(role.permissions, p, False)]
        if bad:
            await ctx.send(f"❄ Rôle refusé : il donne des permissions sensibles ({', '.join(bad)}).")
            return
        db = connect()
        try:
            prepare_db(db)
            db.execute("INSERT OR REPLACE INTO lvl_caps (guild_id, level, role_id, box) VALUES (?,?,?,?)",
                       (ctx.guild.id, level, role.id, box))
            db.commit()
            ready = True
            if box:
                from economy_v2 import service
                ready = not service.box_table_ready(db, ctx.guild.id)
            holders = [r[0] for r in db.execute("SELECT user_id FROM users WHERE guild_id=? AND level>=?",
                                                (ctx.guild.id, level)).fetchall()]
        finally:
            db.close()
        given = 0
        for uid in holders:
            m = ctx.guild.get_member(uid)
            if m is not None and role not in m.roles:
                try:
                    await m.add_roles(role, reason=f"palier niveau {level}")
                    given += 1
                    await asyncio.sleep(0.4)
                except discord.HTTPException:
                    pass
        msg = f"✅ Niveau **{level}** → {role.mention}" + (f" + **{box} BOX**" if box else "") + \
              f". Rôle donné tout de suite à **{given}** membre(s) qui ont déjà ce niveau."
        if box and not ready:
            msg += "\n⚠️ La table de BOX n'est pas configurée (`w.ecoset box_table`) : les BOX ne seront pas données."
        await ctx.send(msg, allowed_mentions=discord.AllowedMentions.none())

    @bot.command(name="level", aliases=["rank", "niveau"], help="Ta carte de niveau. [@membre]")
    async def level_cmd(ctx, member: discord.Member = None):
        if ctx.guild is None:
            return
        m = member or ctx.author
        db = connect()
        try:
            u = ef.get_user(db, ctx.guild.id, m.id)
            lvl, xp = u["level"], u["xp"]
            rank = rank_of(db, ctx.guild.id, lvl, xp)
        finally:
            db.close()
        file = await card_file(m, lvl, xp, rank)
        if file is not None:
            await ctx.send(file=file)
            return
        have, need = progress(lvl, xp)
        await ctx.send(embed=ef.frost_embed(title=f"📈 {m.display_name} — niveau {lvl}",
                                            desc=f"XP : **{have}/{need}** (total {xp})\nRang : **#{rank}**"))

    @bot.command(name="lvltop", aliases=["classement"], help="Classement des niveaux du serveur.")
    async def lvltop(ctx):
        if ctx.guild is None:
            return
        db = connect()
        try:
            rows = db.execute("SELECT user_id, level, xp FROM users WHERE guild_id=? ORDER BY xp DESC LIMIT 10",
                              (ctx.guild.id,)).fetchall()
        finally:
            db.close()
        medals = ["🥇", "🥈", "🥉"]
        lines = [f"{medals[i] if i < 3 else f'**{i + 1}.**'} <@{r['user_id']}> — niveau **{r['level']}** · {r['xp']} XP"
                 for i, r in enumerate(rows)]
        await ctx.send(embed=ef.frost_embed(title="🏆 Classement des niveaux", desc="\n".join(lines) or "Personne pour l'instant."),
                       allowed_mentions=discord.AllowedMentions.none())

    extra._levels = {"handle_xp": handle_xp, "level_up": level_up, "on_message": on_message,
                     "lvl_channel": lvl_channel, "grant_roles": grant_roles, "last_gain": last_gain}
