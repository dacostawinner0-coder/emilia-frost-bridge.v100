"""Prestige : jauge 0-100, baisse naturelle, repos, coût des activités rémunératrices.

Valeurs de départ (réglables avec w.ecoset ; écrites seulement si elles sont vides) :
  prestige_start = 70          prestige initial
  prestige_decay_per_hour = 0.5   baisse naturelle par heure
  prestige_dog_factor = 0.5    Chien Noël : la baisse est divisée par 2 (jamais de hausse)

COMMANDES
  !prestige [@membre]   jauge, baisse prévue, protection, prochain repos.
  !repos                +10 de Prestige, utilisable toutes les 6 h (bloqué en prison).

ACTIVITÉS RÉMUNÉRATRICES (cahier §5.1)
  Chaque gain d'Argent d'une activité (claim, mine, pute, trafic, contrebande, hack, rob,
  braquage, garde, contrat, banque) coûte du Prestige selon le gain :
      moins de 2 000 → −1     moins de 4 000 → −2     4 000 et plus → −3
  Les récompenses de BOX/GÂCHA/quêtes, les transferts et les achats n'en coûtent pas.

NON FAIT (le cahier ne donne pas les valeurs) : conséquences « du lendemain », accidents
(`accident_rules`), protection par objet WINNERMUSK.
"""
from __future__ import annotations

import time

import discord

REST_GAIN = 10.0
REST_COOLDOWN = 6 * 3600
DEFAULTS = {"prestige_start": 70.0, "prestige_decay_per_hour": 0.5, "prestige_dog_factor": 0.5}
ACTIVITY_KINDS = {"claim", "mine", "pute", "trafic", "contrebande", "hack", "rob", "braquage",
                  "garde", "contrat", "banque_service"}


def cost_for(gain: int) -> int:
    return 1 if gain < 2000 else 2 if gain < 4000 else 3


def bar(value: float, length: int = 20) -> str:
    filled = max(0, min(length, round(length * value / 100)))
    return "█" * filled + "░" * (length - filled)


def human(seconds: int) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    h, m = divmod(seconds // 60, 60)
    return f"{h} h {m:02d}" if m else f"{h} h"


def apply(extra) -> None:
    ef = extra.ef
    bot = extra.bot
    connect = extra.connect
    from economy_v2 import catalog, params, service

    def seed(db, guild_id: int) -> None:
        for key, value in DEFAULTS.items():
            if params.get(db, guild_id, key) is None:
                params.set_(db, guild_id, key, value)

    def write(db, g, u, value, now) -> None:
        db.execute("INSERT INTO eco_prestige (guild_id,user_id,value,last_update) VALUES (?,?,?,?) "
                   "ON CONFLICT(guild_id,user_id) DO UPDATE SET value=excluded.value, last_update=excluded.last_update",
                   (g, u, value, now))

    # ── coût des activités : branché sur l'écriture des gains, dans la même transaction ──
    original_adjust = service._adjust

    def adjust_with_prestige(db, g, u, currency, delta, kind, ref="", now=None):
        result = original_adjust(db, g, u, currency, delta, kind, ref, now)
        if currency == service.ARGENT and delta > 0 and kind in ACTIVITY_KINDS:
            try:
                n = service._now(now)
                value = service.prestige_get(db, g, u, n)
                if value is not None:
                    write(db, g, u, max(0.0, value - cost_for(int(delta))), n)
            except Exception as ex:
                print(f"prestige: {type(ex).__name__}: {ex}", flush=True)
        return result

    service._adjust = adjust_with_prestige

    @bot.listen("on_ready")
    async def _prestige_seed_ready():
        db = connect()
        try:
            for guild in bot.guilds:
                try:
                    seed(db, guild.id)
                except Exception as ex:
                    print(f"prestige seed {guild.id}: {ex}", flush=True)
        finally:
            db.close()

    @bot.listen("on_guild_join")
    async def _prestige_seed_join(guild):
        db = connect()
        try:
            seed(db, guild.id)
        finally:
            db.close()

    for name in ("prestige", "repos"):
        bot.remove_command(name)
    try:
        extra.CATEGORIES["💰 Économie"] = set(extra.CATEGORIES["💰 Économie"]) | {"prestige", "repos"}
    except Exception:
        pass

    @bot.command(name="prestige", help="Ta jauge de Prestige (0-100). [@membre]")
    async def prestige(ctx, member: discord.Member = None):
        if ctx.guild is None:
            return
        m = member or ctx.author
        g, now = ctx.guild.id, int(time.time())
        db = connect()
        try:
            seed(db, g)
            value = service.prestige_get(db, g, m.id, now)
            decay = params.get(db, g, "prestige_decay_per_hour") or 0.0
            dog_factor = params.get(db, g, "prestige_dog_factor")
            has_dog = service.item_qty(db, g, m.id, catalog.DOG_KEY) > 0
            rest_left = service.cooldown_remaining(db, g, m.id, "repos", now)
        finally:
            db.close()
        if value is None:
            return await ctx.send("❄ Le Prestige n'est pas configuré (`w.ecoset prestige_start`).")
        rate = decay * (dog_factor if (has_dog and dog_factor is not None) else 1.0)
        lines = [f"`{bar(value)}` **{value:.1f}** / 100"]
        if rate > 0:
            lines.append(f"📉 Baisse naturelle : **{rate:.2f} / h**" + (" (🐕 Chien Noël)" if has_dog else "")
                         + (f" → 0 dans {human(value / rate * 3600)}" if value > 0 else ""))
        lines.append("🛏️ Repos : **disponible** (`!repos`)" if rest_left == 0
                     else f"🛏️ Prochain repos dans **{human(rest_left)}**")
        lines.append("💼 Les activités qui rapportent de l'Argent font baisser le Prestige de 1 à 3 points.")
        await ctx.send(embed=ef.frost_embed(title=f"👑 Prestige de {m.display_name}", desc="\n".join(lines),
                                            color=ef.ICE))

    @bot.command(name="repos", help="Te reposer : +10 de Prestige, toutes les 6 h.")
    async def repos(ctx):
        if ctx.guild is None:
            return
        g, u, now = ctx.guild.id, ctx.author.id, int(time.time())
        db = connect()
        try:
            seed(db, g)
            with service.transaction(db):
                service.assert_free(db, g, u, now)
                value = service.prestige_get(db, g, u, now)
                if value is None:
                    return await ctx.send("❄ Le Prestige n'est pas configuré.")
                if value >= 100:
                    return await ctx.send("👑 Ton Prestige est déjà au maximum.")
                service._use_cooldown(db, g, u, "repos", REST_COOLDOWN, now)
                new = min(100.0, value + REST_GAIN)
                write(db, g, u, new, now)
        except service.OnCooldown as ex:
            return await ctx.send(f"🛏️ Tu es encore reposé : prochain repos dans **{human(ex.remaining)}**.")
        except service.EconomyError as ex:
            return await ctx.send(f"❄ {ex}")
        finally:
            db.close()
        await ctx.send(f"🛏️ Tu te reposes. Prestige : **{value:.1f} → {new:.1f}**. "
                       f"Prochain repos dans {human(REST_COOLDOWN)}.")

    extra._prestige = {"seed": seed, "cost_for": cost_for}
