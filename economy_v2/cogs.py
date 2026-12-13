"""Couche Discord de l'économie v2 : commandes, panneaux interactifs, tâches planifiées.

Toute la logique métier est dans `service.py` (testée sans Discord). Ici : présentation,
permissions, délivrance des récompenses Discord et reprise après redémarrage.
Installée par `install(bot)` ; REMPLACE les anciennes commandes économiques en conflit
(daily, mine, claim-membre, solde, payer, alias market/trade) au lieu de les empiler.
"""
from __future__ import annotations

import io
import json
import re
import time
import uuid

import discord
from discord.ext import commands, tasks

from . import catalog, params, schema, service as s
from .catalog import ARGENT, CURRENCY_LABEL, FLOCONS, FROST

VIEW_TIMEOUT = 120
_last_message_count: dict[tuple[int, int], float] = {}


def _ef():
    import emilia_frost as ef
    return ef


# ══════════════════════════════════════════════════════════════════════════
#  Utilitaires
# ══════════════════════════════════════════════════════════════════════════
def ts(t: int, style: str = "R") -> str:
    """Horodatage Discord : stocké en UTC, affiché à l'heure locale de chaque lecteur."""
    return f"<t:{int(t)}:{style}>"


def money(amount: int, currency: str = ARGENT) -> str:
    return f"**{_ef().fmt(amount)}** {CURRENCY_LABEL[currency]}"


def embed(title, desc=None, color=None, fields=None):
    ef = _ef()
    return ef.frost_embed(title=title, desc=desc, color=color or ef.ICE, fields=fields)


def explain(exc: Exception) -> str:
    """Message français affichable pour une erreur métier."""
    if isinstance(exc, s.Jailed):
        return f"🚔 Tu es en prison jusqu'à {ts(exc.release_at)}. Les activités économiques sont bloquées (les transferts restent possibles)."
    if isinstance(exc, s.OnCooldown):
        return f"⏳ Disponible {ts(int(time.time()) + exc.remaining)}."
    if isinstance(exc, s.QuotaReached):
        return f"🎰 Quota de tirages atteint. Prochaine fenêtre {ts(exc.resets_at)}."
    if isinstance(exc, s.InsufficientFunds):
        return f"❄ Solde insuffisant ({exc.currency})."
    if isinstance(exc, s.WrongJob):
        return f"❄ Ce métier est requis : **{exc.needed}** (`!buyjob`)."
    if isinstance(exc, params.NotConfigured):
        return ("🛠️ Ce paramètre n'est pas encore configuré par le propriétaire : "
                + ", ".join(f"`{k}`" for k in exc.keys) + ".")
    if isinstance(exc, s.DuplicateOperation):
        return "❄ Opération déjà traitée (aucun double débit)."
    if isinstance(exc, s.EconomyError):
        return f"❄ {exc}"
    return "❄ Une erreur est survenue ; l'opération n'a pas été effectuée."


async def respond(target, *, content=None, embed_=None, view=None, ephemeral=False):
    """Envoie via ctx ou interaction sans lever si l'interaction a déjà reçu une réponse."""
    kwargs = {"content": content, "embed": embed_, "view": view}
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    if isinstance(target, discord.Interaction):
        if target.response.is_done():
            return await target.followup.send(ephemeral=ephemeral, **kwargs)
        return await target.response.send_message(ephemeral=ephemeral, **kwargs)
    return await target.send(**kwargs)


def with_db(fn):
    """Ouvre/ferme une connexion SQLite autour de fn(db) et renvoie (résultat, erreur)."""
    db = _ef().connect()
    try:
        return fn(db), None
    except (s.EconomyError, params.NotConfigured) as exc:
        return None, exc
    except Exception as exc:            # inattendu : ne jamais laisser une demi-opération
        print("economy_v2:", repr(exc))
        return None, exc
    finally:
        db.close()


async def run(target, fn, *, ephemeral=False):
    result, err = with_db(fn)
    if err is not None:
        await respond(target, content=explain(err), ephemeral=ephemeral)
        return None
    return result


def human(member) -> bool:
    return member is not None and not member.bot


def check_target(ctx, member: discord.Member) -> str | None:
    if member.bot:
        return "❄ Les bots ne sont pas des cibles valides."
    if member.id == ctx.author.id:
        return "❄ Tu ne peux pas te cibler toi-même."
    return None


def admin_ok(ctx) -> bool:
    return _ef().admin_check(ctx)


def owner_ok(ctx) -> bool:
    ef = _ef()
    return bool(ef.OWNER_ID and ctx.author.id == ef.OWNER_ID)


# ── Vues ──────────────────────────────────────────────────────────────────────
class OwnedView(discord.ui.View):
    """Vue liée à son auteur : l'autorisation est revérifiée à chaque clic."""

    def __init__(self, author_id: int, timeout: float = VIEW_TIMEOUT):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.message: discord.Message | None = None
        self.token = uuid.uuid4().hex

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❄ Ce panneau ne t'appartient pas.", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(content="⌛ Ce panneau a expiré — relance la commande.", view=self)
            except discord.HTTPException:
                pass


class ConfirmView(OwnedView):
    def __init__(self, author_id, on_confirm, label="Confirmer"):
        super().__init__(author_id, 60)
        self.on_confirm = on_confirm
        self.confirm.label = label

    @discord.ui.button(style=discord.ButtonStyle.success, label="Confirmer")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True                       # un seul clic = une seule opération
        await interaction.response.edit_message(view=self)
        await self.on_confirm(interaction, self.token)
        self.stop()

    @discord.ui.button(style=discord.ButtonStyle.secondary, label="Annuler")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="❄ Opération annulée.", embed=None, view=None)
        self.stop()


async def confirm_then(ctx, question: embed, on_confirm, label="Confirmer"):
    view = ConfirmView(ctx.author.id, on_confirm, label)
    view.message = await ctx.send(embed=question, view=view)


class AmountModal(discord.ui.Modal, title="Montant"):
    amount = discord.ui.TextInput(label="Montant (entier positif)", min_length=1, max_length=18)

    def __init__(self, on_submit_cb):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cb = on_submit_cb

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.amount.value).replace(" ", "").replace("_", "")
        if not raw.isdigit() or int(raw) <= 0:
            await interaction.response.send_message("❄ Montant invalide : entier positif requis.", ephemeral=True)
            return
        await self.cb(interaction, int(raw))


# ══════════════════════════════════════════════════════════════════════════
#  Portefeuille, profil, conversion
# ══════════════════════════════════════════════════════════════════════════
def profile_embed(db, member: discord.Member) -> discord.Embed:
    g, u = member.guild.id, member.id
    b = s.balances(db, g, u)
    job = s.job_of(db, g, u)
    job_name = next((j["name"] for j in s.list_jobs(db) if j["job_key"] == job), "Aucun")
    crim = s.crim_get(db, g, u)
    prest = s.prestige_get(db, g, u)
    jail = s.jail_release_at(db, g, u)
    ins = s.insurance_active(db, g, u)
    fields = [
        (CURRENCY_LABEL[ARGENT], _ef().fmt(b[ARGENT]), True),
        ("🏦 Banque", _ef().fmt(b["bank"]), True),
        (CURRENCY_LABEL[FROST], _ef().fmt(b[FROST]), True),
        (CURRENCY_LABEL[FLOCONS], _ef().fmt(b[FLOCONS]), True),
        ("💼 Métier", job_name, True),
        ("⭐ Popularité", str(s.popularity(db, g, u)), True),
        ("🕶️ Criminalité", "—" if crim is None else f"{crim:.1f}/100", True),
        ("👑 Prestige", "—" if prest is None else f"{prest:.1f}/100", True),
        ("🛡️ Assurance+", f"jusqu'à {ts(ins)}" if ins else "Inactive", True),
    ]
    if jail:
        fields.append(("🚔 Prison", f"Libération {ts(jail)}", False))
    e = embed(f"Portefeuille de {member.display_name}", None, fields=fields)
    e.set_thumbnail(url=member.display_avatar.url)
    return e


class ConversionView(OwnedView):
    def __init__(self, ctx, member):
        super().__init__(ctx.author.id)
        self.member = member
        self.direction: str | None = None
        self.amount: int | None = None
        self._sync()

    def _preview(self) -> str:
        if not self.direction or not self.amount:
            return "Choisis un sens puis un montant."
        if self.direction == "argent_to_frost":
            frost = self.amount // catalog.ARGENT_PER_FROST
            if frost < 1:
                return f"❄ Minimum {catalog.ARGENT_PER_FROST} Argent pour 1 Frost."
            return (f"Débit : {money(frost * catalog.ARGENT_PER_FROST)}\nCrédit : {money(frost, FROST)}"
                    + ("\n*Le reste n'est pas débité.*" if self.amount % catalog.ARGENT_PER_FROST else ""))
        return f"Débit : {money(self.amount, FROST)}\nCrédit : {money(self.amount * catalog.ARGENT_PER_FROST)}"

    def _sync(self):
        self.confirm.disabled = not (self.direction and self.amount)
        self.a2f.style = discord.ButtonStyle.primary if self.direction == "argent_to_frost" else discord.ButtonStyle.secondary
        self.f2a.style = discord.ButtonStyle.primary if self.direction == "frost_to_argent" else discord.ButtonStyle.secondary

    def panel(self, db=None) -> discord.Embed:
        db_ = db or _ef().connect()
        try:
            b = s.balances(db_, self.member.guild.id, self.member.id)
        finally:
            if db is None:
                db_.close()
        return embed("🔁 Conversion", f"Taux fixe : **{catalog.ARGENT_PER_FROST} Argent = 1 Frost** (sans frais).",
                     fields=[("Soldes", f"{money(b[ARGENT])}\n{money(b[FROST], FROST)}", False),
                             ("Aperçu", self._preview(), False)])

    async def _refresh(self, interaction):
        self._sync()
        await interaction.response.edit_message(embed=self.panel(), view=self)

    @discord.ui.button(label="Argent → Frost", row=0)
    async def a2f(self, interaction, button):
        self.direction = "argent_to_frost"
        await self._refresh(interaction)

    @discord.ui.button(label="Frost → Argent", row=0)
    async def f2a(self, interaction, button):
        self.direction = "frost_to_argent"
        await self._refresh(interaction)

    @discord.ui.button(label="Montant", style=discord.ButtonStyle.secondary, row=1)
    async def set_amount(self, interaction, button):
        async def cb(inter, value):
            self.amount = value
            self._sync()
            await inter.response.edit_message(embed=self.panel(), view=self)
        await interaction.response.send_modal(AmountModal(cb))

    @discord.ui.button(label="Confirmer", style=discord.ButtonStyle.success, row=1, disabled=True)
    async def confirm(self, interaction, button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(view=self)
        res, err = with_db(lambda db: s.convert(db, self.member.guild.id, self.member.id, self.direction,
                                                self.amount, op_id=f"conv:{self.token}:{self.direction}:{self.amount}"))
        if err:
            await interaction.followup.send(explain(err), ephemeral=True)
            return
        e = embed("🧾 Reçu de conversion", fields=[
            ("Reçu n°", f"`{res['receipt']}`", True), ("Date", ts(time.time(), "f"), True),
            ("Débité", money(res["debited"], res["from"]), True), ("Crédité", money(res["credited"], res["to"]), True)])
        await interaction.followup.send(embed=e)
        self.stop()


# ══════════════════════════════════════════════════════════════════════════
#  Métiers
# ══════════════════════════════════════════════════════════════════════════
def jobs_embed(db, g, u) -> discord.Embed:
    current = s.job_of(db, g, u)
    xmas = params.get(db, g, "xmas_enabled")
    lines = []
    for j in s.list_jobs(db):
        if j["job_key"] == "papa_noel" and not xmas:
            continue
        tag = "" if j["price_status"] == "confirmé" else " *(prix provisoire)*"
        mark = " ✅" if j["job_key"] == current else ""
        lines.append(f"**{j['name']}**{mark} — `{j['command']}` — {money(j['price'], j['currency'])}{tag}\n"
                     f"{j['description']}")
    b = s.balances(db, g, u)
    return embed("💼 Métiers", "\n\n".join(lines), fields=[
        ("Tes soldes", f"{money(b[FROST], FROST)}  {money(b[FLOCONS], FLOCONS)}", False)])


class JobSelect(discord.ui.Select):
    def __init__(self, jobs):
        super().__init__(placeholder="Choisis un métier…", options=[
            discord.SelectOption(label=j["name"], value=j["job_key"],
                                 description=f"{j['price']} {'Frost' if j['currency'] == FROST else 'Flocons'}")
            for j in jobs])

    async def callback(self, interaction: discord.Interaction):
        key = self.values[0]
        guild = interaction.guild
        db = _ef().connect()
        try:
            job = db.execute("SELECT * FROM eco_jobs WHERE job_key=?", (key,)).fetchone()
            current = s.job_of(db, guild.id, interaction.user.id)
        finally:
            db.close()
        if current == key:
            await interaction.response.send_message("❄ Tu exerces déjà ce métier.", ephemeral=True)
            return
        q = embed("Confirmer l'achat",
                  f"Acheter **{job['name']}** pour {money(job['price'], job['currency'])} ?\n"
                  "Ton métier actuel sera **remplacé**. Tes délais de commandes spéciales sont conservés.")

        async def go(inter, token):
            res, err = with_db(lambda d: s.buy_job(d, guild.id, interaction.user.id, key, op_id=f"job:{token}"))
            await inter.followup.send(explain(err) if err else
                                      f"✅ Tu es maintenant **{res['job']}** ({money(res['price'], res['currency'])} débités).")
        view = ConfirmView(interaction.user.id, go, "Acheter")
        await interaction.response.send_message(embed=q, view=view, ephemeral=True)


class JobsView(OwnedView):
    def __init__(self, author_id, jobs):
        super().__init__(author_id)
        self.add_item(JobSelect(jobs))


# ══════════════════════════════════════════════════════════════════════════
#  WINNESTORE
# ══════════════════════════════════════════════════════════════════════════
class StoreView(OwnedView):
    def __init__(self, ctx, items, next_at):
        super().__init__(ctx.author.id)
        self.items, self.next_at, self.index = items, next_at, 0
        self.guild = ctx.guild
        self._sync()

    def _sync(self):
        self.prev.disabled = self.index <= 0
        self.next.disabled = self.index >= len(self.items) - 1

    def page(self) -> discord.Embed:
        it = self.items[self.index]
        stock = "illimité" if it["quantity"] is None else str(it["quantity"])
        return embed(f"🛍️ WINNESTORE — {it['name']}", fields=[
            ("Catégorie", it["category"], True), ("Rareté", it["rarity"], True),
            ("Prix", money(it["price_frost"], FROST), True), ("Stock du cycle", stock, True),
            ("Prochaine rotation", ts(self.next_at), True)]).set_footer(
            text=f"Article {self.index + 1}/{len(self.items)} — rotation toutes les 4 h")

    @discord.ui.button(label="◀", row=0)
    async def prev(self, interaction, button):
        self.index -= 1
        self._sync()
        await interaction.response.edit_message(embed=self.page(), view=self)

    @discord.ui.button(label="▶", row=0)
    async def next(self, interaction, button):
        self.index += 1
        self._sync()
        await interaction.response.edit_message(embed=self.page(), view=self)

    @discord.ui.button(label="Acheter", style=discord.ButtonStyle.success, row=0)
    async def buy(self, interaction, button):
        it = self.items[self.index]
        g = self.guild.id

        async def go(inter, token):
            res, err = with_db(lambda db: s.store_buy(db, g, interaction.user.id, it["item_key"], op_id=f"store:{token}"))
            await inter.followup.send(explain(err) if err else
                                      f"✅ **{res['name']}** acheté pour {money(res['price'], FROST)}. Reçu enregistré.")
        view = ConfirmView(interaction.user.id, go, "Acheter")
        await interaction.response.send_message(
            embed=embed("Confirmer l'achat", f"**{it['name']}** pour {money(it['price_frost'], FROST)} ?"),
            view=view, ephemeral=True)


# ══════════════════════════════════════════════════════════════════════════
#  GÂCHA, BOX
# ══════════════════════════════════════════════════════════════════════════
def reward_text(db, r: dict) -> str:
    if r["type"] in (ARGENT, FROST, FLOCONS):
        return money(r["amount"], r["type"])
    if r["type"] == "item":
        info = s.item_info(db, r["key"])
        return f"🎁 **{info['name'] if info else r['key']}**"
    if r["type"] == "card":
        return "💌 une **carte spéciale** (envoyée en DM)"
    return "?"


class GachaView(OwnedView):
    def __init__(self, ctx):
        super().__init__(ctx.author.id)
        self.guild = ctx.guild

    async def _pull(self, interaction, payment):
        def do(db):
            res = s.gacha_pull(db, self.guild.id, interaction.user.id, payment, op_id=f"gacha:{interaction.id}")
            return res, reward_text(db, res)
        out, err = with_db(do)
        if err:
            await interaction.response.send_message(explain(err), ephemeral=True)
            return
        res, text = out
        await interaction.response.send_message(
            embed=embed("🎰 GÂCHA", f"Tu obtiens : {text}", fields=[
                ("Tirages restants", f"{res['remaining']}/{catalog.GACHA_QUOTA}", True),
                ("Nouvelle fenêtre", ts(res["resets_at"]), True)]), ephemeral=True)

    @discord.ui.button(label="Tirer (1 Frost)", style=discord.ButtonStyle.primary)
    async def with_frost(self, interaction, button):
        await self._pull(interaction, "frost")

    @discord.ui.button(label="Tirer (2 pts de popularité)", style=discord.ButtonStyle.secondary)
    async def with_pop(self, interaction, button):
        await self._pull(interaction, "popularity")


class BoxButton(discord.ui.DynamicItem[discord.ui.Button], template=r"eco:box:(?P<id>\d+)"):
    """Bouton persistant : survit aux redémarrages (le custom_id porte l'identifiant de BOX)."""

    def __init__(self, box_id: int):
        super().__init__(discord.ui.Button(label="Ouvrir la BOX", emoji="🎁", style=discord.ButtonStyle.success,
                                           custom_id=f"eco:box:{box_id}"))
        self.box_id = box_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        if interaction.guild_id is None:
            return
        out, err = with_db(lambda db: (lambda r: (r, reward_text(db, r)))(
            s.box_open(db, interaction.guild_id, self.box_id, interaction.user.id,
                       op_id=f"boxopen:{self.box_id}:{interaction.user.id}")))
        if err:
            msg = "🎁 Cette BOX est déjà fermée." if isinstance(err, s.NotAvailable) else explain(err)
            await interaction.response.send_message(msg, ephemeral=True)
            return
        res, text = out
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="BOX ouverte", disabled=True, style=discord.ButtonStyle.secondary))
        await interaction.response.edit_message(
            embed=embed("🎁 BOX ouverte !", f"{interaction.user.mention} remporte : {text}"), view=view)


# ══════════════════════════════════════════════════════════════════════════
#  Installation
# ══════════════════════════════════════════════════════════════════════════
def install(bot: commands.Bot) -> None:
    ef = _ef()
    import emilia_extra as extra

    # ── 1. Remplacer (et non empiler) les anciennes implémentations ───────────
    for name in ("daily", "mine", "solde", "payer"):
        bot.remove_command(name)
    legacy_claim = bot.get_command("claim")
    legacy_claim_cb = legacy_claim.callback if legacy_claim else None
    bot.remove_command("claim")
    bot.tree.remove_command("daily")
    for cmd_name, alias in (("marche", "market"), ("echange", "trade")):
        cmd = bot.get_command(cmd_name)
        if cmd and alias in cmd.aliases:
            cmd.aliases = [a for a in cmd.aliases if a != alias]
        bot.all_commands.pop(alias, None)

    # ── 2. Routage des préfixes ────────────────────────────────────────────────
    staff_new = {"setbox", "setopup", "marketadd", "marketremove", "questadd", "questlist"}
    owner_new = {"ecoparams", "ecoset", "jobprice", "jobclaim", "winneprice", "xmasprice", "ecogive"}
    for target in (extra.STAFF_COMMANDS, ef.STAFF_COMMANDS):
        target.discard("claim")          # « claim » est double : +claim (ticket) / !claim (métier)
        target.update(staff_new)
    extra.OWNER_COMMANDS.update(owner_new)
    extra.CATEGORIES["💰 Économie"] = (set(extra.CATEGORIES["💰 Économie"]) - {"claim"}) | {
        "conversion", "buyjob", "claim", "trade", "trafic", "garde", "contrebande", "contrat", "contratvalider",
        "banque", "hack", "braquage", "rob", "pute", "weekly", "topup", "up", "down", "popup", "winnestore",
        "market", "noel", "gacha", "carte", "sac", "assuranceplus", "setbox", "setopup", "marketadd",
        "marketremove", "questadd", "questlist", "ecoparams", "ecoset", "jobprice", "jobclaim", "winneprice",
        "xmasprice", "ecogive"}

    def add(name, **kw):
        def deco(fn):
            return bot.command(name=name, **kw)(fn)
        return deco

    # ── Portefeuille / transferts ──────────────────────────────────────────────
    @add("solde", aliases=["balance", "wallet"], help="Ton portefeuille : Argent, Frost, Flocons, métier, jauges.")
    async def solde(ctx, member: discord.Member = None):
        m = member or ctx.author
        e, err = with_db(lambda db: profile_embed(db, m))
        await ctx.send(embed=e) if e else await ctx.send(explain(err))

    @add("payer", aliases=["pay"], help="Payer un membre. <membre> <montant> [argent|frost|flocons]")
    async def payer(ctx, member: discord.Member, amount: int, currency: str = ARGENT):
        bad = check_target(ctx, member)
        if bad:
            return await ctx.send(bad)
        currency = currency.lower()
        if currency not in catalog.CURRENCIES:
            return await ctx.send("❄ Monnaies : argent, frost, flocons.")
        _, err = with_db(lambda db: s.transfer(db, ctx.guild.id, ctx.author.id, member.id, amount, currency,
                                               op_id=f"pay:{ctx.message.id}"))
        await ctx.send(explain(err) if err else f"💸 {money(amount, currency)} envoyés à {member.mention}.",
                       allowed_mentions=discord.AllowedMentions.none())

    @add("conversion", help="Panneau de conversion Argent ↔ Frost (650 Argent = 1 Frost).")
    async def conversion(ctx):
        err_state = with_db(lambda db: s.assert_free(db, ctx.guild.id, ctx.author.id))[1]
        if err_state:
            return await ctx.send(explain(err_state))
        view = ConversionView(ctx, ctx.author)
        view.message = await ctx.send(embed=view.panel(), view=view)

    @add("sac", aliases=["bag", "items"], help="Ton inventaire (objets v2).")
    async def sac(ctx):
        rows, err = with_db(lambda db: s.inventory(db, ctx.guild.id, ctx.author.id))
        if err:
            return await ctx.send(explain(err))
        text = "\n".join(f"• **{r['name']}** ×{r['quantity']} {('— ' + r['rarity']) if r['rarity'] else ''}" for r in rows)
        await ctx.send(embed=embed("🎒 Inventaire", text or "Vide pour l'instant."))

    # ── Métiers ────────────────────────────────────────────────────────────────
    @add("buyjob", help="Afficher / acheter un métier (Frost).")
    async def buyjob(ctx):
        def build(db):
            xmas = params.get(db, ctx.guild.id, "xmas_enabled")
            jobs = [j for j in s.list_jobs(db) if xmas or j["job_key"] != "papa_noel"]
            return jobs_embed(db, ctx.guild.id, ctx.author.id), jobs
        out, err = with_db(build)
        if err:
            return await ctx.send(explain(err))
        e, jobs = out
        view = JobsView(ctx.author.id, jobs)
        view.message = await ctx.send(embed=e, view=view)

    async def _after_income(ctx):
        acc, err = with_db(lambda db: s.maybe_accident(db, ctx.guild.id, ctx.author.id))
        if acc:
            await ctx.send(f"⚠️ **{acc['name']}** : frais de {money(acc['total'])}"
                           + (f" (Assurance+ en prend {money(acc['covered'])})." if acc["covered"] else "."))

    async def claim_job_cmd(ctx):
        res, err = with_db(lambda db: s.claim_job(db, ctx.guild.id, ctx.author.id))
        if err:
            return await ctx.send(explain(err))
        await ctx.send(embed=embed("💼 Gains du métier", f"Métier **{res['job']}** : {money(res['amount'])}."))
        await _after_income(ctx)

    @add("claim", help="!claim : gains du métier actif · +claim : prendre un ticket en charge (staff).")
    async def claim(ctx):
        if (ctx.prefix or "").strip() == "+" and legacy_claim_cb:
            return await legacy_claim_cb(ctx)
        await claim_job_cmd(ctx)

    @add("mine", help="Extraire des minerais (1 h). Un Mineur produit davantage.")
    async def mine(ctx):
        res, err = with_db(lambda db: s.mine(db, ctx.guild.id, ctx.author.id))
        if err:
            return await ctx.send(explain(err))
        note = ""
        if res["miner"] and not res["bonus_active"]:
            note = "\n*Bonus Mineur : multiplicateur non configuré (`mine_job_multiplier`).*"
        await ctx.send(embed=embed("⛏️ Mine", f"Minerai : **{res['ore']}**\nGain : {money(res['reward'])}{note}"))
        await _after_income(ctx)

    # ── Marché des joueurs ─────────────────────────────────────────────────────
    @bot.group(name="trade", invoke_without_command=True, help="Marché des joueurs : trade | sell <objet> <prix> [qté] | buy <id> | cancel <id>")
    async def trade(ctx):
        rows, err = with_db(lambda db: s.listings(db, ctx.guild.id))
        if err:
            return await ctx.send(explain(err))
        text = "\n".join(f"`#{r['listing_id']}` **{r['name']}** ×{r['quantity']} — {money(r['price'])} — <@{r['seller_id']}>"
                         for r in rows)
        await ctx.send(embed=embed("🏷️ Marché des joueurs", text or "Aucune annonce.\nMarchand : `!trade sell <objet> <prix>`."),
                       allowed_mentions=discord.AllowedMentions.none())

    def resolve_item(db, g, u, text):
        key = text.strip().lower()
        for r in s.inventory(db, g, u):
            if r["item_key"].lower() == key or r["name"].lower() == key:
                return r["item_key"]
        return text.strip()

    @trade.command(name="sell")
    async def trade_sell(ctx, price: int, *, item: str):
        def go(db):
            key = resolve_item(db, ctx.guild.id, ctx.author.id, item)
            return s.listing_create(db, ctx.guild.id, ctx.author.id, key, price)
        lid, err = with_db(go)
        await ctx.send(explain(err) if err else f"🏷️ Annonce **#{lid}** publiée jusqu'à la vente.")

    @trade.command(name="buy")
    async def trade_buy(ctx, listing_id: int):
        res, err = with_db(lambda db: s.listing_buy(db, ctx.guild.id, ctx.author.id, listing_id,
                                                    op_id=f"trade:{ctx.message.id}"))
        await ctx.send(explain(err) if err else f"✅ Achat effectué pour {money(res['price'])}.")

    @trade.command(name="cancel")
    async def trade_cancel(ctx, listing_id: int):
        _, err = with_db(lambda db: s.listing_cancel(db, ctx.guild.id, ctx.author.id, listing_id))
        await ctx.send(explain(err) if err else "✅ Annonce retirée.")

    # ── Activités illégales (fictives) ──────────────────────────────────────────
    NARR = {"success": "✅ Réussite", "fail": "❌ Échec", "arrested": "🚔 Arrestation (2 h de prison)"}

    def _result_embed(title, outcome, delta):
        sign = f"+{_ef().fmt(delta)}" if delta > 0 else _ef().fmt(delta)
        return embed(title, f"{outcome}\nVariation : **{sign}** {CURRENCY_LABEL[ARGENT]}")

    def say_result(title, outcome, delta):
        return {"embed": _result_embed(title, outcome, delta)}

    @add("trafic", help="Trafiquant : activité fictive de trafic (5 h).")
    async def trafic(ctx):
        res, err = with_db(lambda db: s.run_activity(db, ctx.guild.id, ctx.author.id, "trafic"))
        await (ctx.send(explain(err)) if err else ctx.send(**say_result("Trafic fictif", NARR[res["outcome"]], res["delta"])))

    @add("contrebande", help="Contrebandier : mission fictive de transport (5 h).")
    async def contrebande(ctx):
        res, err = with_db(lambda db: s.run_activity(db, ctx.guild.id, ctx.author.id, "contrebande"))
        await (ctx.send(explain(err)) if err else ctx.send(**say_result("Contrebande fictive", NARR[res["outcome"]], res["delta"])))

    @add("pute", help="Activité de jeu fictive, non sexuelle (événements narratifs).")
    async def pute(ctx):
        res, err = with_db(lambda db: s.run_pute(db, ctx.guild.id, ctx.author.id))
        if err:
            return await ctx.send(explain(err))
        extra_txt = "\n🚔 Tu es arrêté(e) : 2 h de prison." if res["arrested"] else ""
        await ctx.send(embed=embed("🎭 Activité fictive", f"« {res['text']} »{extra_txt}\n"
                                   f"Variation : **{_ef().fmt(res['delta'])}**"))

    async def theft_cmd(ctx, member, mode, label):
        bad = check_target(ctx, member)
        if bad:
            return await ctx.send(bad)
        res, err = with_db(lambda db: s.theft(db, ctx.guild.id, ctx.author.id, member.id, mode))
        if err:
            return await ctx.send(explain(err))
        outcome = res["outcome"]
        if outcome == "success":
            text = f"✅ Réussite : {money(res['amount'])} détournés (jeu).\n"
        elif outcome == "arrested":
            text = "🚔 Échec avec arrestation : 2 h de prison."
        elif outcome == "nothing":
            text = "✅ Réussite… mais la cible n'avait rien à prendre."
        else:
            text = "❌ Échec sans arrestation."
        await ctx.send(embed=embed(label, text))

    @add("rob", help="Tenter de voler une partie du portefeuille d'un membre (jeu).")
    async def rob(ctx, member: discord.Member):
        await theft_cmd(ctx, member, "rob", "🕶️ Vol de portefeuille")

    @add("braquage", help="Tenter de voler une partie de la banque d'un membre (jeu).")
    async def braquage(ctx, member: discord.Member):
        await theft_cmd(ctx, member, "braquage", "🏦 Braquage")

    @add("hack", help="Hacker : détournement entièrement fictif dans la base du bot.")
    async def hack(ctx, member: discord.Member):
        await theft_cmd(ctx, member, "hack", "💻 Hack fictif")

    @add("garde", help="Garde : tenter une capture d'activité illégale récente (5 h).")
    async def garde(ctx):
        res, err = with_db(lambda db: s.garde_capture(db, ctx.guild.id, ctx.author.id))
        if err:
            return await ctx.send(explain(err))
        if res["outcome"] == "captured":
            await ctx.send(embed=embed("🚨 Capture", f"<@{res['target']}> est envoyé en prison jusqu'à {ts(res['release_at'])}.\n"
                                       f"Récompense : {money(res['reward'])}"),
                           allowed_mentions=discord.AllowedMentions.none())
        elif res["outcome"] == "missed":
            await ctx.send("🚨 La cible t'a échappé.")
        else:
            await ctx.send("🚨 Aucune activité illégale récente à surveiller.")

    @add("contrat", help="Assassin : recevoir un contrat fictif (cible + échéance).")
    async def contrat(ctx):
        humans = [m.id for m in ctx.guild.members if not m.bot]
        res, err = with_db(lambda db: s.contract_create(db, ctx.guild.id, ctx.author.id, humans))
        if err:
            return await ctx.send(explain(err))
        await ctx.send(embed=embed("📜 Contrat fictif", f"Cible de jeu : <@{res['target']}>\nÉchéance : {ts(res['deadline'])}\n"
                                   f"Récompense : {money(res['reward'])}\nValide avec `!contratvalider`."),
                       allowed_mentions=discord.AllowedMentions.none())

    @add("contratvalider", help="Valider la mission du contrat en cours (nom provisoire).")
    async def contratvalider(ctx):
        res, err = with_db(lambda db: s.contract_validate(db, ctx.guild.id, ctx.author.id))
        if err:
            return await ctx.send(explain(err))
        await ctx.send("⌛ Contrat expiré." if res["status"] == "expired" else f"✅ Mission validée : {money(res['reward'])}.")

    @add("banque", help="Banquier : protéger la banque d'un membre pendant 24 h.")
    async def banque(ctx, member: discord.Member):
        if member.bot:
            return await ctx.send("❄ Cible invalide.")
        res, err = with_db(lambda db: s.bank_protect(db, ctx.guild.id, ctx.author.id, member.id))
        if err:
            return await ctx.send(explain(err))
        await ctx.send(f"🛡️ Banque de {member.mention} protégée jusqu'à {ts(res['expires_at'])}."
                       + (f" Coût : {money(res['cost'])}." if res["cost"] else ""),
                       allowed_mentions=discord.AllowedMentions.none())

    # ── Assurance+, cartes ─────────────────────────────────────────────────────
    @add("assuranceplus", aliases=["assurance+"], help="Souscrire l'Assurance+ (7 jours, Frost).")
    async def assuranceplus(ctx):
        price, err = with_db(lambda db: params.require(db, ctx.guild.id, "assurance_plus_price")["assurance_plus_price"])
        if err:
            return await ctx.send(explain(err))

        async def go(inter, token):
            res, e2 = with_db(lambda db: s.buy_insurance_plus(db, ctx.guild.id, ctx.author.id, op_id=f"ins:{token}"))
            await inter.followup.send(explain(e2) if e2 else
                                      f"🛡️ Assurance+ active jusqu'à {ts(res['expires_at'])} (50 % des frais admissibles).")
        await confirm_then(ctx, embed("Assurance+", f"7 jours pour {money(price, FROST)}. Couvre **50 %** des frais admissibles "
                                      "(réparations, accidents, frais imprévus) — jamais les objets."), go, "Souscrire")

    @add("carte", help="Utiliser une carte spéciale reçue en DM. <code>")
    async def carte(ctx, *, code: str):
        def go(db):
            r = s.redeem_card(db, ctx.guild.id, ctx.author.id, code)
            return reward_text(db, r)
        text, err = with_db(go)
        await ctx.send(explain(err) if err else f"💌 Carte utilisée : {text}")

    # ── Boutiques ──────────────────────────────────────────────────────────────
    @add("winnestore", aliases=["winstore"], help="Boutique officielle (Frost) — rotation toutes les 4 h.")
    async def winnestore(ctx):
        view_data, err = with_db(lambda db: s.store_view(db, ctx.guild.id))
        if err:
            return await ctx.send(explain(err))
        if not view_data["items"]:
            return await ctx.send("🛍️ Aucun article n'a encore de prix en Frost. Le propriétaire doit les fixer "
                                  "(`w.winneprice <article> <prix>`).")
        view = StoreView(ctx, [dict(i) for i in view_data["items"]], view_data["next_at"])
        view.message = await ctx.send(embed=view.page(), view=view)

    @add("noel", aliases=["boutiquenoel"], help="Boutique de Noël (Flocons). <article> pour acheter.")
    async def noel(ctx, *, article: str = ""):
        def data(db):
            if not params.get(db, ctx.guild.id, "xmas_enabled"):
                raise s.NotAvailable("La boutique de Noël est fermée.")
            return db.execute("SELECT * FROM eco_items WHERE source='xmas' AND active=1 ORDER BY price_flocons").fetchall()
        items, err = with_db(data)
        if err:
            return await ctx.send(explain(err))
        if not article:
            lines = [f"**{i['name']}** — `{i['item_key']}` — "
                     + (money(i["price_flocons"], FLOCONS) + ("" if i["price_status"] == "confirmé" else " *(provisoire)*")
                        if i["price_flocons"] else "prix à définir")
                     + (f"\n*{i['notes']}*" if i["notes"] else "") for i in items]
            return await ctx.send(embed=embed("🎄 Boutique de Noël", "\n".join(lines) + "\n\nAchat : `!noel <clé>`"))
        key = next((i["item_key"] for i in items if article.lower() in (i["item_key"], i["name"].lower())), None)
        if not key:
            return await ctx.send("❄ Article inconnu.")

        async def go(inter, token):
            res, e2 = with_db(lambda db: s.xmas_buy(db, ctx.guild.id, ctx.author.id, key, op_id=f"xmas:{token}"))
            await inter.followup.send(explain(e2) if e2 else f"🎄 **{res['name']}** acheté pour {money(res['price'], FLOCONS)}.")
        await confirm_then(ctx, embed("Confirmer l'achat", f"Acheter **{key}** ?"), go, "Acheter")

    @add("gacha", help="GÂCHA de Noël : 10 tirages / 2 h (1 Frost ou 2 pts de popularité).")
    async def gacha(ctx):
        view = GachaView(ctx)
        view.message = await ctx.send(embed=embed("🎰 GÂCHA de Noël",
            f"{catalog.GACHA_QUOTA} tirages par joueur toutes les 2 h. **1 Frost** ou **2 points de popularité** par tirage "
            "(jamais d'Argent)."), view=view)

    # ── MARKET du serveur ──────────────────────────────────────────────────────
    @add("market", help="Boutique du serveur. <id> pour acheter.")
    async def market(ctx, item_id: int = 0):
        if not item_id:
            rows, err = with_db(lambda db: s.server_items(db, ctx.guild.id))
            if err:
                return await ctx.send(explain(err))
            text = "\n".join(f"`#{r['id']}` **{r['name']}** — {money(r['price'], r['currency'])}"
                             + ("" if r["quantity"] is None else f" — stock {r['quantity']}")
                             + (f"\n{r['description']}" if r["description"] else "") for r in rows)
            return await ctx.send(embed=embed("🏪 MARKET", (text or "Aucun article.") + "\n\nAchat : `!market <id>`"))

        async def go(inter, token):
            order, err = with_db(lambda db: s.server_item_buy(db, ctx.guild.id, ctx.author.id, item_id, op_id=f"market:{token}"))
            if err:
                return await inter.followup.send(explain(err))
            ok, why = await deliver_market(ctx.guild, ctx.author, order["item"])
            if ok:
                with_db(lambda db: s.server_item_finalize(db, order["order_id"]))
                await inter.followup.send(f"✅ **{order['item']['name']}** livré.")
            else:
                with_db(lambda db: s.server_item_refund(db, order["order_id"], why))
                await inter.followup.send(f"❄ Livraison impossible ({why}) : tu as été **remboursé**.")
        row, err = with_db(lambda db: db.execute("SELECT * FROM eco_server_items WHERE id=? AND guild_id=? AND active=1",
                                                 (item_id, ctx.guild.id)).fetchone())
        if err or not row:
            return await ctx.send("❄ Article introuvable.")
        await confirm_then(ctx, embed("Confirmer l'achat", f"**{row['name']}** pour {money(row['price'], row['currency'])} ?"), go, "Acheter")

    async def deliver_market(guild, member, item) -> tuple[bool, str]:
        kind, payload = item["kind"], item["payload"]
        try:
            if kind == "role":
                role = guild.get_role(int(payload))
                if role is None:
                    return False, "rôle introuvable"
                await member.add_roles(role, reason="MARKET Emilia Frost")
            elif kind in ("argent", "frost", "flocons"):
                _, err = with_db(lambda db: s.adjust(db, guild.id, member.id, kind, int(payload), "market_livraison"))
                if err:
                    return False, "crédit impossible"
            elif kind == "xp":
                db = _ef().connect()
                try:
                    db.execute("UPDATE users SET xp=xp+? WHERE guild_id=? AND user_id=?", (int(payload), guild.id, member.id))
                    db.commit()
                finally:
                    db.close()
            elif kind == "level":
                db = _ef().connect()
                try:
                    db.execute("UPDATE users SET level=level+? WHERE guild_id=? AND user_id=?", (int(payload), guild.id, member.id))
                    db.commit()
                finally:
                    db.close()
            else:   # item, perk, access, service : remis comme objet d'inventaire à honorer
                _, err = with_db(lambda db: s.add_item(db, guild.id, member.id, f"market:{item['id']}"))
                if err:
                    return False, "inventaire indisponible"
            return True, ""
        except (ValueError, discord.HTTPException):
            return False, "livraison Discord refusée"

    # ── Popularité & quêtes ────────────────────────────────────────────────────
    async def pop(ctx, member, delta):
        bad = check_target(ctx, member)
        if bad:
            return await ctx.send(bad)
        res, err = with_db(lambda db: s.pop_give(db, ctx.guild.id, ctx.author.id, member.id, delta))
        if err:
            return await ctx.send(explain(err))
        extra_txt = f"\n🎄 Bonus : {reward_text_simple(res['bonus'])}" if res["bonus"] else ""
        await ctx.send(f"{'⬆️' if delta > 0 else '⬇️'} {member.mention} : **{res['points']}** point(s).{extra_txt}",
                       allowed_mentions=discord.AllowedMentions.none())

    def reward_text_simple(r):
        return money(r["amount"], r["type"]) if r.get("type") in catalog.CURRENCIES else "🎁"

    @add("up", help="+1 point de popularité à un membre.")
    async def up(ctx, member: discord.Member):
        await pop(ctx, member, +1)

    @add("down", help="-1 point de popularité à un membre.")
    async def down(ctx, member: discord.Member):
        await pop(ctx, member, -1)

    @add("popup", help="Obtenir 1 à 12 points de popularité (12 h).")
    async def popup(ctx):
        res, err = with_db(lambda db: s.popup(db, ctx.guild.id, ctx.author.id))
        if err:
            return await ctx.send(explain(err))
        await ctx.send(f"⭐ +**{res['gain']}** point(s) — total **{res['points']}**."
                       + (f"\n🎄 Bonus : {reward_text_simple(res['bonus'])}" if res["bonus"] else ""))

    def board_embed(db, guild):
        rows = s.top_popularity(db, guild.id)
        text = "\n".join(f"**{i}.** <@{r['user_id']}> — {r['points']} pts" for i, r in enumerate(rows, 1))
        return embed("🌟 Classement de popularité", text or "Personne pour l'instant.")

    @add("topup", help="Classement de popularité.")
    async def topup(ctx):
        e, err = with_db(lambda db: board_embed(db, ctx.guild))
        await ctx.send(embed=e, allowed_mentions=discord.AllowedMentions.none()) if e else await ctx.send(explain(err))

    async def quests_cmd(ctx, period):
        rows, err = with_db(lambda db: s.quests_for(db, ctx.guild.id, ctx.author.id, period))
        if err:
            return await ctx.send(explain(err))
        if not rows:
            return await ctx.send("📜 Aucun modèle de quête configuré (`+questadd`).")
        lines = [f"{'✅' if r['status'] == 'done' else '▫️'} **{r['title']}** — {r['progress']}/{r['target']} — "
                 f"récompense {money(r['reward_amount'], r['reward_currency'])}" for r in rows]
        await ctx.send(embed=embed(f"📜 Quêtes {'quotidiennes' if period == 'daily' else 'hebdomadaires'}",
                                   "\n".join(lines) + f"\nRenouvellement {ts(max(r['expires_at'] for r in rows))}"))

    @add("daily", help="Tes 3 quêtes quotidiennes (renouvelées toutes les 24 h).")
    async def daily(ctx):
        await quests_cmd(ctx, "daily")

    @add("weekly", help="Tes 4 quêtes hebdomadaires (renouvelées tous les 7 jours).")
    async def weekly(ctx):
        await quests_cmd(ctx, "weekly")

    # ── Staff / propriétaire ───────────────────────────────────────────────────
    def guard_admin(ctx):
        return admin_ok(ctx)

    @add("setbox", help="Configurer le salon de la BOX collective (toutes les 2 h).")
    async def setbox(ctx, channel: discord.TextChannel):
        if not guard_admin(ctx):
            return await ctx.send(ef.q("no_perm"))
        def go(db):
            with s.transaction(db):
                db.execute("INSERT INTO eco_box_config (guild_id,channel_id,next_at) VALUES (?,?,?) "
                           "ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id", (ctx.guild.id, channel.id, int(time.time())))
            return s.box_table_ready(db, ctx.guild.id)
        missing, err = with_db(go)
        await ctx.send(explain(err) if err else f"🎁 BOX configurée dans {channel.mention}."
                       + (f"\n🛠️ Paramètres manquants avant la 1ʳᵉ BOX : {', '.join(missing)}." if missing else ""))

    @add("setopup", help="Configurer le salon du classement de popularité (mis à jour toutes les heures).")
    async def setopup(ctx, channel: discord.TextChannel):
        if not guard_admin(ctx):
            return await ctx.send(ef.q("no_perm"))
        def go(db):
            with s.transaction(db):
                db.execute("INSERT INTO eco_pop_board (guild_id,channel_id,message_id) VALUES (?,?,NULL) "
                           "ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, message_id=NULL",
                           (ctx.guild.id, channel.id))
        _, err = with_db(go)
        await ctx.send(explain(err) if err else f"🌟 Classement publié dans {channel.mention} chaque heure.")

    @add("marketadd", help="+marketadd nom | prix | devise | type | valeur | quantité(ou -) | description")
    async def marketadd(ctx, *, spec: str):
        if not guard_admin(ctx):
            return await ctx.send(ef.q("no_perm"))
        parts = [p.strip() for p in spec.split("|")]
        if len(parts) < 5:
            return await ctx.send("❄ Format : `nom | prix | devise | type | valeur | quantité | description`\n"
                                  f"Types : {', '.join(s.SERVER_ITEM_KINDS)} — devises : argent, frost, flocons.")
        name, price, currency, kind, payload = parts[:5]
        qty = parts[5] if len(parts) > 5 else "-"
        desc = parts[6] if len(parts) > 6 else ""
        try:
            quantity = None if qty in ("-", "", "illimité") else int(qty)
            item_id, err = with_db(lambda db: s.server_item_add(db, ctx.guild.id, name, int(price), currency.lower(),
                                                                kind.lower(), payload, quantity, desc))
        except ValueError:
            return await ctx.send("❄ Prix et quantité doivent être des nombres.")
        await ctx.send(explain(err) if err else f"🏪 Article **#{item_id}** créé.")

    @add("marketremove", help="Retirer un article du MARKET. <id>")
    async def marketremove(ctx, item_id: int):
        if not guard_admin(ctx):
            return await ctx.send(ef.q("no_perm"))
        _, err = with_db(lambda db: s.server_item_remove(db, ctx.guild.id, item_id))
        await ctx.send(explain(err) if err else "✅ Article retiré.")

    @add("questadd", help="+questadd <daily|weekly> <métrique> <objectif> <devise> <récompense> <titre…>")
    async def questadd(ctx, period: str, metric: str, target: int, currency: str, reward: int, *, title: str):
        if not guard_admin(ctx):
            return await ctx.send(ef.q("no_perm"))
        _, err = with_db(lambda db: s.quest_template_add(db, ctx.guild.id, period.lower(), metric.lower(), title,
                                                         target, currency.lower(), reward))
        await ctx.send(explain(err) if err else f"📜 Modèle ajouté. Métriques : {', '.join(s.QUEST_METRICS)}.")

    @add("questlist", help="Lister les modèles de quêtes.")
    async def questlist(ctx):
        if not guard_admin(ctx):
            return await ctx.send(ef.q("no_perm"))
        rows, err = with_db(lambda db: db.execute("SELECT * FROM eco_quest_templates WHERE guild_id=? AND active=1",
                                                  (ctx.guild.id,)).fetchall())
        await ctx.send(embed=embed("📜 Modèles", "\n".join(
            f"`{r['id']}` {r['period']} · {r['metric']} ×{r['target']} → {r['reward_amount']} {r['reward_currency']} — {r['title']}"
            for r in rows) or "Aucun modèle.")) if not err else await ctx.send(explain(err))

    async def owner_only(ctx):
        if not owner_ok(ctx):
            await ctx.send(ef.q("no_perm"))
            return False
        return True

    @add("ecoparams", help="Rapport des paramètres économiques et de ceux qui restent à décider.")
    async def ecoparams(ctx):
        if not await owner_only(ctx):
            return
        def build(db):
            lines, missing = [], 0
            for key, (typ, default, desc, confirmed) in params.DEFS.items():
                val = params.get(db, ctx.guild.id, key)
                if val is None:
                    missing += 1
                lines.append(f"{'⚠️ À DÉFINIR' if val is None else '✅'} {key} [{typ}] = {json.dumps(val, ensure_ascii=False)} — {desc}")
            jobs = [f"{j['name']}: {j['price']} {j['currency']} ({j['price_status']}), claim: "
                    + ("non défini" if j["claim_interval"] is None else f"{j['claim_interval']}s {j['claim_min']}-{j['claim_max']}")
                    for j in s.list_jobs(db)]
            unpriced = [r["name"] for r in db.execute("SELECT name FROM eco_items WHERE source='winnestore' AND price_frost IS NULL")]
            xm = [f"{r['name']}: {r['price_flocons']} ({r['price_status']})" for r in
                  db.execute("SELECT name,price_flocons,price_status FROM eco_items WHERE source='xmas'")]
            return (f"{missing} paramètre(s) à définir sur {len(params.DEFS)}\n\n" + "\n".join(lines)
                    + "\n\n== Métiers ==\n" + "\n".join(jobs)
                    + "\n\n== WINNESTORE sans prix Frost ==\n" + ", ".join(unpriced or ["aucun"])
                    + "\n\n== Boutique de Noël ==\n" + "\n".join(xm))
        text, err = with_db(build)
        if err:
            return await ctx.send(explain(err))
        await ctx.send(file=discord.File(io.BytesIO(text.encode("utf-8")), filename="parametres_economie.txt"))

    @add("ecoset", help="w.ecoset <clé> <valeur|vide>")
    async def ecoset(ctx, key: str, *, value: str):
        if not await owner_only(ctx):
            return
        try:
            parsed = params.parse_value(key, value)
        except params.ParamError as exc:
            return await ctx.send(f"❄ {exc}")
        _, err = with_db(lambda db: params.set_(db, ctx.guild.id, key, parsed))
        await ctx.send(explain(err) if err else f"✅ `{key}` mis à jour.")

    @add("jobprice", help="w.jobprice <métier> <prix>")
    async def jobprice(ctx, job: str, price: int):
        if not await owner_only(ctx):
            return
        _, err = with_db(lambda db: s.set_job_price(db, job.lower(), price))
        await ctx.send(explain(err) if err else "✅ Prix du métier confirmé.")

    @add("jobclaim", help="w.jobclaim <métier> <intervalle_secondes> <min> <max>")
    async def jobclaim(ctx, job: str, interval: int, low: int, high: int):
        if not await owner_only(ctx):
            return
        if interval <= 0 or low < 0 or high < low:
            return await ctx.send("❄ Valeurs invalides.")
        _, err = with_db(lambda db: s.set_job_claim(db, job.lower(), interval, low, high))
        await ctx.send(explain(err) if err else "✅ Fréquence et gains de !claim configurés.")

    @add("winneprice", help="w.winneprice <article> <prix_frost> [stock_par_cycle]")
    async def winneprice(ctx, item: str, price: int, stock: int | None = None):
        if not await owner_only(ctx):
            return
        _, err = with_db(lambda db: s.set_store_price(db, item, price, stock))
        await ctx.send(explain(err) if err else "✅ Prix WINNESTORE fixé.")

    @add("xmasprice", help="w.xmasprice <article> <prix_flocons>")
    async def xmasprice(ctx, item: str, price: int):
        if not await owner_only(ctx):
            return
        _, err = with_db(lambda db: s.set_xmas_price(db, item, price))
        await ctx.send(explain(err) if err else "✅ Prix de Noël fixé.")

    @add("ecogive", help="w.ecogive <membre> <argent|frost|flocons> <montant> (journalisé)")
    async def ecogive(ctx, member: discord.Member, currency: str, amount: int):
        if not await owner_only(ctx):
            return
        if member.bot or currency.lower() not in catalog.CURRENCIES or amount == 0:
            return await ctx.send("❄ Paramètres invalides.")
        _, err = with_db(lambda db: s.adjust(db, ctx.guild.id, member.id, currency.lower(), amount,
                                             "admin_give", f"par:{ctx.author.id}"))
        await ctx.send(explain(err) if err else f"✅ {money(amount, currency.lower())} → {member.mention}.",
                       allowed_mentions=discord.AllowedMentions.none())

    # ── 3. Vues persistantes, base et tâches planifiées ───────────────────────────
    bot.add_dynamic_items(BoxButton)
    original_setup = bot.setup_hook

    async def setup_hook():
        db = ef.connect()
        try:
            schema.init_db(db, ef.DB_PATH)
        finally:
            db.close()
        if original_setup:
            await original_setup()
        bot.add_dynamic_items(BoxButton)

    bot.setup_hook = setup_hook

    @tasks.loop(seconds=30)
    async def box_loop():
        now = int(time.time())
        db = ef.connect()
        try:
            rows = db.execute("SELECT * FROM eco_box_config WHERE next_at<=?", (now,)).fetchall()
            for cfg in rows:
                g = cfg["guild_id"]
                if s.box_table_ready(db, g):
                    with s.transaction(db):                       # report : rien n'est inventé
                        db.execute("UPDATE eco_box_config SET next_at=? WHERE guild_id=?", (now + 600, g))
                    continue
                channel = bot.get_channel(cfg["channel_id"])
                if channel is None:
                    with s.transaction(db):
                        db.execute("UPDATE eco_box_config SET next_at=? WHERE guild_id=?", (now + 600, g))
                    continue
                box_id = s.box_create(db, g, cfg["channel_id"], now)
                view = discord.ui.View(timeout=None)
                view.add_item(BoxButton(box_id))
                try:
                    msg = await channel.send(embed=embed("🎁 Une BOX apparaît !",
                                             "Le **premier** à cliquer remporte la récompense (une seule par BOX)."), view=view)
                    with s.transaction(db):
                        db.execute("UPDATE eco_boxes SET message_id=? WHERE box_id=?", (msg.id, box_id))
                except discord.HTTPException:
                    with s.transaction(db):
                        db.execute("UPDATE eco_boxes SET status='expired' WHERE box_id=?", (box_id,))
        except Exception as exc:
            print("box_loop:", repr(exc))
        finally:
            db.close()

    @tasks.loop(seconds=30)
    async def outbox_loop():
        db = ef.connect()
        try:
            for row in s.outbox_pending(db):
                guild = bot.get_guild(row["guild_id"])
                member = guild.get_member(row["user_id"]) if guild else None
                payload = json.loads(row["payload"])
                if row["kind"] == "journal":                  # journal privé : salon « log admin », jamais public
                    cid = ef.config_get(db, row["guild_id"], "log_admin_id")
                    channel = bot.get_channel(int(cid)) if cid else None
                    try:
                        if channel is not None:
                            await channel.send(embed=embed("📒 Journal économie", f"<@{row['user_id']}> — {payload['text']}"),
                                               allowed_mentions=discord.AllowedMentions.none())
                        s.outbox_mark(db, row["id"], channel is not None)
                    except discord.HTTPException:
                        s.outbox_mark(db, row["id"], False)
                    continue
                if row["kind"] == "owner_note":
                    owner = bot.get_user(ef.OWNER_ID) if ef.OWNER_ID else None
                    try:
                        if owner is not None:
                            await owner.send(payload["text"])
                        s.outbox_mark(db, row["id"], owner is not None)
                    except discord.HTTPException:
                        s.outbox_mark(db, row["id"], False)
                    continue
                if member is None:
                    s.outbox_mark(db, row["id"], False)
                    continue
                try:
                    if row["kind"] == "card_dm":
                        r = payload["reward"]
                        exp = f"\nExpire {ts(payload['expires_at'])}." if payload.get("expires_at") else ""
                        await member.send(embed=embed("💌 Carte spéciale", f"Code (usage unique) : `{payload['code']}`\n"
                                                      f"Récompense : **{json.dumps(r, ensure_ascii=False)}**{exp}\n"
                                                      f"Utilise `!carte {payload['code']}` sur le serveur **{guild.name}**."))
                    elif row["kind"] == "theft_victim":
                        await member.send(embed=embed("🕶️ Tu as été volé(e)", f"Dans le jeu, {money(payload['amount'])} t'ont été pris "
                                                      f"sur **{guild.name}**."))
                    s.outbox_mark(db, row["id"], True)
                except discord.HTTPException:
                    s.outbox_mark(db, row["id"], False)
        except Exception as exc:
            print("outbox_loop:", repr(exc))
        finally:
            db.close()

    @tasks.loop(minutes=60)
    async def board_loop():
        db = ef.connect()
        try:
            for cfg in db.execute("SELECT * FROM eco_pop_board").fetchall():
                guild = bot.get_guild(cfg["guild_id"])
                channel = bot.get_channel(cfg["channel_id"])
                if not guild or not channel:
                    continue
                e = board_embed(db, guild)
                try:
                    if cfg["message_id"]:
                        try:
                            msg = await channel.fetch_message(cfg["message_id"])
                            await msg.edit(embed=e)
                            continue
                        except discord.NotFound:
                            pass
                    msg = await channel.send(embed=e)
                    with s.transaction(db):
                        db.execute("UPDATE eco_pop_board SET message_id=? WHERE guild_id=?", (msg.id, guild.id))
                except discord.HTTPException:
                    pass
        except Exception as exc:
            print("board_loop:", repr(exc))
        finally:
            db.close()

    @tasks.loop(seconds=60)
    async def voice_loop():
        db = ef.connect()
        try:
            for guild in bot.guilds:
                for vc in guild.voice_channels:
                    if vc == guild.afk_channel:
                        continue
                    for m in vc.members:
                        if not m.bot and not m.voice.self_deaf:
                            s.quest_progress(db, guild.id, m.id, "voice", 1)
        except Exception as exc:
            print("voice_loop:", repr(exc))
        finally:
            db.close()

    @bot.listen("on_message")
    async def count_messages(message: discord.Message):
        if message.author.bot or message.guild is None or not message.content:
            return
        if message.content[:1] in ("!", "+") or message.content.lower().startswith("w."):
            return                                   # les commandes ne comptent pas comme discussion
        key = (message.guild.id, message.author.id)
        nowm = time.monotonic()
        if nowm - _last_message_count.get(key, 0) < 10:      # anti-spam technique minimal
            return
        _last_message_count[key] = nowm
        with_db(lambda db: s.quest_progress(db, message.guild.id, message.author.id, "message", 1))

    @bot.listen("on_ready")
    async def start_economy_loops():
        for loop in (box_loop, outbox_loop, board_loop, voice_loop):
            if not loop.is_running():
                loop.start()

    from .cogs2 import install2
    install2(bot)
