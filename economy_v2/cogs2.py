"""Couche Discord n°2 : familles, Ballon d'Or mensuel, mini-jeux sans mise.

Installée par `cogs.install` (appelle `install2`). Remplace les anciennes commandes `famille`, `guerre`,
`ballonor`, `ballonpayprice`, `pileouface`, `des`, `roulette`, `blackjack`, `courses` (mises d'Argent interdites
par le cahier) au lieu de les empiler.
"""
from __future__ import annotations

import asyncio
import json
import random
import time

import discord
from discord.ext import commands, tasks

from . import ballon, families as fam, games, params, service as s
from .catalog import ARGENT, CURRENCY_LABEL
from .cogs import (OwnedView, ConfirmView, confirm_then, embed, explain, money, respond, ts, with_db, _ef, admin_ok,
                   owner_ok)

REMOVED_COMMANDS = ("famille", "guerre", "ballonor", "ballonpayprice", "pileouface", "des", "roulette",
                    "blackjack", "courses")
LOBBY_SECONDS = 20


# ══════════════════════════════════════════════════════════════════════════
#  Familles
# ══════════════════════════════════════════════════════════════════════════
class FamilyNameModal(discord.ui.Modal, title="Créer une famille"):
    name = discord.ui.TextInput(label="Nom de la famille", min_length=2, max_length=fam.NAME_MAX)

    def __init__(self, author_id):
        super().__init__(timeout=120)
        self.author_id = author_id

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        res, err = with_db(lambda db: fam.create(db, interaction.guild_id, interaction.user.id, str(self.name.value),
                                                 op_id=f"famcreate:{interaction.id}"))
        await interaction.followup.send(explain(err) if err else f"👪 Famille **{self.name.value}** créée ({fam.CREATE_COST} Argent débités).",
                                        ephemeral=True)


class FamilyCreateView(OwnedView):
    @discord.ui.button(label="Créer ma famille", style=discord.ButtonStyle.success)
    async def create(self, interaction, button):
        await interaction.response.send_modal(FamilyNameModal(self.author_id))


class InviteView(discord.ui.View):
    """Seul l'invité peut accepter ou refuser."""

    def __init__(self, target_id: int):
        super().__init__(timeout=fam.INVITE_TTL)
        self.target_id = target_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.target_id:
            await interaction.response.send_message("❄ Cette invitation ne t'est pas destinée.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Accepter", style=discord.ButtonStyle.success)
    async def accept(self, interaction, button):
        name, err = with_db(lambda db: fam.accept_invite(db, interaction.guild_id, interaction.user.id))
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(content=explain(err) if err else f"👪 Tu as rejoint **{name}** !", view=self)
        self.stop()

    @discord.ui.button(label="Refuser", style=discord.ButtonStyle.danger)
    async def refuse(self, interaction, button):
        with_db(lambda db: db.execute("DELETE FROM eco_family_invites WHERE guild_id=? AND user_id=?",
                                      (interaction.guild_id, interaction.user.id)) and db.commit())
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(content="❄ Invitation refusée.", view=self)
        self.stop()


def family_embed(db, g, fid) -> discord.Embed:
    st = fam.stats(db, g, fid)
    f = fam.family(db, g, fid)
    members = db.execute("SELECT user_id, grade FROM eco_family_members WHERE family_id=? ORDER BY grade, joined_at", (fid,)).fetchall()
    icon = {"chef": "👑", "majeur": "⭐", "membre": "•"}
    lines = "\n".join(f"{icon[m['grade']]} <@{m['user_id']}> — {m['grade']}" for m in members)
    bal = st["balance"]
    caisse = f"**{_ef().fmt(bal)}** {CURRENCY_LABEL[ARGENT]}" + ("  🔻 *dette*" if bal < 0 else "")
    return embed(f"👪 {f['name']}", lines, fields=[("Caisse", caisse, True), ("Membres", str(st["members"]), True),
                                                   ("Popularité cumulée", str(st["popularity"]), True)])


# ══════════════════════════════════════════════════════════════════════════
#  Ballon d'Or — vote persistant
# ══════════════════════════════════════════════════════════════════════════
class BallonVoteSelect(discord.ui.Select):
    def __init__(self, guild: discord.Guild, event_id: int, cands: list[int]):
        opts = []
        for uid in cands:
            m = guild.get_member(uid)
            opts.append(discord.SelectOption(label=(m.display_name if m else f"Membre {uid}")[:100], value=str(uid)))
        super().__init__(placeholder=f"Choisis jusqu'à {ballon.FINALISTS} candidats", min_values=1,
                         max_values=min(ballon.FINALISTS, len(opts)), options=opts)
        self.event_id = event_id

    async def callback(self, interaction: discord.Interaction):
        picks = [int(v) for v in self.values]
        n, err = with_db(lambda db: ballon.vote(db, interaction.guild_id, self.event_id, interaction.user.id, picks))
        await interaction.response.edit_message(content=explain(err) if err else f"🗳️ Vote enregistré ({n} candidat(s)). Tu peux le modifier jusqu'à la clôture.", view=None)


class BallonVoteButton(discord.ui.DynamicItem[discord.ui.Button], template=r"eco:bvote:(?P<id>\d+)"):
    def __init__(self, event_id: int):
        super().__init__(discord.ui.Button(label="Voter", emoji="🗳️", style=discord.ButtonStyle.primary,
                                           custom_id=f"eco:bvote:{event_id}"))
        self.event_id = event_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        if interaction.guild is None or interaction.user.bot:
            return
        cands, err = with_db(lambda db: (ballon.event(db, self.event_id), ballon.candidates(db, self.event_id)))
        if err or not cands[0]:
            return await interaction.response.send_message("❄ Vote indisponible.", ephemeral=True)
        ev, ids = cands
        now = int(time.time())
        if not (ev["vote_start"] <= now < ev["vote_end"]):
            return await interaction.response.send_message("🗳️ Le vote n'est pas ouvert.", ephemeral=True)
        view = discord.ui.View(timeout=120)
        view.add_item(BallonVoteSelect(interaction.guild, self.event_id, ids))
        await interaction.response.send_message("Choisis tes finalistes :", view=view, ephemeral=True)


# ══════════════════════════════════════════════════════════════════════════
#  Mini-jeux
# ══════════════════════════════════════════════════════════════════════════
class Lobby(discord.ui.View):
    """Salon d'attente : invitations, acceptation/refus, compte à rebours, jusqu'à 4 participants."""

    def __init__(self, host: discord.Member, game: str, invited: list[discord.Member]):
        super().__init__(timeout=None)
        self.host, self.game = host, game
        self.players: list[discord.Member] = [host]
        self.invited = {m.id for m in invited}
        self.refused: set[int] = set()
        self.bots = 0
        self.started = asyncio.Event()
        self.message: discord.Message | None = None
        self.deadline = time.time() + LOBBY_SECONDS

    def _full(self):
        return len(self.players) + self.bots >= games.MAX_PLAYERS

    def render(self) -> discord.Embed:
        names = [m.mention for m in self.players] + ["🤖 Bot"] * self.bots
        left = max(0, int(self.deadline - time.time()))
        invited = ""
        if self.invited:
            pending = [f"<@{i}>" for i in self.invited if i not in {m.id for m in self.players} and i not in self.refused]
            invited = "\nInvités en attente : " + (", ".join(pending) or "aucun")
        return embed(f"🎲 {self.game}", "Aucune mise : la récompense éventuelle est fixe.\n"
                     f"Participants ({len(names)}/{games.MAX_PLAYERS}) : " + ", ".join(names) + invited
                     + f"\nDébut dans **{left} s**" + ("" if self.invited else " — ouvert à tous"))

    async def interaction_check(self, interaction):
        return True

    @discord.ui.button(label="Rejoindre / Accepter", style=discord.ButtonStyle.success)
    async def join(self, interaction, button):
        u = interaction.user
        if u.bot or any(m.id == u.id for m in self.players):
            return await interaction.response.send_message("❄ Déjà inscrit.", ephemeral=True)
        if self.invited and u.id not in self.invited:
            return await interaction.response.send_message("❄ Cette partie est sur invitation.", ephemeral=True)
        if self._full():
            return await interaction.response.send_message("❄ Partie complète.", ephemeral=True)
        self.players.append(u)
        await interaction.response.edit_message(embed=self.render(), view=self)

    @discord.ui.button(label="Refuser", style=discord.ButtonStyle.danger)
    async def refuse(self, interaction, button):
        if interaction.user.id in self.invited:
            self.refused.add(interaction.user.id)
            await interaction.response.edit_message(embed=self.render(), view=self)
        else:
            await interaction.response.send_message("❄ Tu n'es pas invité.", ephemeral=True)

    @discord.ui.button(label="Ajouter un bot", style=discord.ButtonStyle.secondary)
    async def add_bot(self, interaction, button):
        if interaction.user.id != self.host.id:
            return await interaction.response.send_message("❄ Réservé à l'hôte.", ephemeral=True)
        if self._full():
            return await interaction.response.send_message("❄ Partie complète.", ephemeral=True)
        self.bots += 1
        await interaction.response.edit_message(embed=self.render(), view=self)

    @discord.ui.button(label="Lancer", style=discord.ButtonStyle.primary)
    async def start(self, interaction, button):
        if interaction.user.id != self.host.id:
            return await interaction.response.send_message("❄ Réservé à l'hôte.", ephemeral=True)
        await interaction.response.defer()
        self.started.set()


async def run_lobby(ctx, game: str, invited: list[discord.Member]):
    lobby = Lobby(ctx.author, game, invited)
    lobby.message = await ctx.send(embed=lobby.render(), view=lobby)
    while time.time() < lobby.deadline and not lobby.started.is_set():
        await asyncio.sleep(5)
        try:
            await lobby.message.edit(embed=lobby.render(), view=lobby)
        except discord.HTTPException:
            pass
    for c in lobby.children:
        c.disabled = True
    if len(lobby.players) + lobby.bots == 1:
        lobby.bots = 1                                  # joueur seul : il affronte un bot
    try:
        await lobby.message.edit(embed=lobby.render(), view=lobby)
    except discord.HTTPException:
        pass
    return lobby.players, lobby.bots


class ChoiceView(discord.ui.View):
    """Collecte un choix par joueur (une seule réponse par personne), résolution anticipée quand tous ont répondu."""

    def __init__(self, humans, options):
        super().__init__(timeout=None)
        self.allowed = {m.id for m in humans}
        self.answers: dict[int, str] = {}
        self.done = asyncio.Event()
        for label, value in options:
            b = discord.ui.Button(label=label, style=discord.ButtonStyle.primary)
            b.callback = self._make(value, label)
            self.add_item(b)

    def _make(self, value, label):
        async def cb(interaction: discord.Interaction):
            if interaction.user.id not in self.allowed:
                return await interaction.response.send_message("❄ Tu ne participes pas à cette partie.", ephemeral=True)
            if interaction.user.id in self.answers:
                return await interaction.response.send_message("❄ Tu as déjà répondu.", ephemeral=True)
            self.answers[interaction.user.id] = value
            await interaction.response.send_message(f"✅ Choix enregistré : **{label}**", ephemeral=True)
            if set(self.answers) >= self.allowed:
                self.done.set()
        return cb


async def collect(ctx, humans, title, desc, options, timeout=20):
    view = ChoiceView(humans, options)
    msg = await ctx.send(embed=embed(title, desc + f"\nTemps : **{timeout} s**"), view=view)
    try:
        await asyncio.wait_for(view.done.wait(), timeout)
    except asyncio.TimeoutError:
        pass
    for c in view.children:
        c.disabled = True
    try:
        await msg.edit(view=view)
    except discord.HTTPException:
        pass
    return view.answers


class NumberView(discord.ui.View):
    def __init__(self, humans):
        super().__init__(timeout=None)
        self.allowed = {m.id for m in humans}
        self.guesses: dict[int, int] = {}
        self.done = asyncio.Event()

    @discord.ui.button(label="Proposer un nombre", style=discord.ButtonStyle.primary)
    async def propose(self, interaction, button):
        if interaction.user.id not in self.allowed:
            return await interaction.response.send_message("❄ Tu ne participes pas.", ephemeral=True)
        if interaction.user.id in self.guesses:
            return await interaction.response.send_message("❄ Déjà proposé.", ephemeral=True)
        view = self

        class Guess(discord.ui.Modal, title="Ton nombre (1-100)"):
            value = discord.ui.TextInput(label="Nombre entre 1 et 100", min_length=1, max_length=3)

            async def on_submit(self, inter):
                raw = str(self.value.value).strip()
                if not raw.isdigit() or not 1 <= int(raw) <= 100:
                    return await inter.response.send_message("❄ Nombre invalide.", ephemeral=True)
                if inter.user.id in view.guesses:
                    return await inter.response.send_message("❄ Déjà proposé.", ephemeral=True)
                view.guesses[inter.user.id] = int(raw)
                await inter.response.send_message("✅ Nombre enregistré.", ephemeral=True)
                if set(view.guesses) >= view.allowed:
                    view.done.set()
        await interaction.response.send_modal(Guess())


class BlackjackView(discord.ui.View):
    def __init__(self, humans, rng):
        super().__init__(timeout=None)
        self.allowed = {m.id for m in humans}
        self.rng = rng
        self.deck = games.new_deck(rng)
        self.hands = {m.id: [self.deck.pop(), self.deck.pop()] for m in humans}
        self.standing: set[int] = set()
        self.done = asyncio.Event()
        for uid, hand in self.hands.items():            # 21 naturel : la main s'arrête seule
            if games.hand_value(hand) >= 21:
                self.standing.add(uid)
        self._check_done()

    def _check_done(self):
        if self.standing >= self.allowed:
            self.done.set()

    def text(self, uid) -> str:
        h = self.hands[uid]
        return f"Ta main : {' '.join(map(str, h))} = **{games.hand_value(h)}**"

    @discord.ui.button(label="Tirer", style=discord.ButtonStyle.primary)
    async def hit(self, interaction, button):
        uid = interaction.user.id
        if uid not in self.allowed or uid in self.standing:
            return await interaction.response.send_message("❄ Action impossible.", ephemeral=True)
        self.hands[uid].append(self.deck.pop())
        if games.hand_value(self.hands[uid]) >= 21:
            self.standing.add(uid)
        await interaction.response.send_message(self.text(uid), ephemeral=True)
        self._check_done()

    @discord.ui.button(label="Rester", style=discord.ButtonStyle.secondary)
    async def stand(self, interaction, button):
        uid = interaction.user.id
        if uid not in self.allowed or uid in self.standing:
            return await interaction.response.send_message("❄ Action impossible.", ephemeral=True)
        self.standing.add(uid)
        await interaction.response.send_message("✋ Tu restes. " + self.text(uid), ephemeral=True)
        self._check_done()

    @discord.ui.button(label="Voir ma main", style=discord.ButtonStyle.secondary)
    async def show(self, interaction, button):
        if interaction.user.id in self.allowed:
            await interaction.response.send_message(self.text(interaction.user.id), ephemeral=True)
        else:
            await interaction.response.send_message("❄ Tu ne participes pas.", ephemeral=True)


# ══════════════════════════════════════════════════════════════════════════
#  Installation
# ══════════════════════════════════════════════════════════════════════════
def install2(bot: commands.Bot) -> None:
    ef = _ef()
    import emilia_extra as extra

    # ── Remplacer les anciens modules ───────────────────────────────────────────
    for name in REMOVED_COMMANDS:
        bot.remove_command(name)
    for loop_name in ("family_upkeep_loop", "war_loop"):         # ces boucles travaillaient sur l'ancien système
        loop = getattr(ef, loop_name, None)
        if loop is not None:
            loop.start = lambda *a, **k: None
    ef.bank_interest_loop.start = lambda *a, **k: None          # doublon d'intérêts sans garde (voir rapport)

    staff_new = {"setballon"}
    owner_new = {"ballonaward", "ballonresolve", "ballonstatus", "famdues"}
    for target in (extra.STAFF_COMMANDS, ef.STAFF_COMMANDS):
        target.update(staff_new)
        target.difference_update(REMOVED_COMMANDS)
    extra.OWNER_COMMANDS.update(owner_new)
    for cat in extra.CATEGORIES:
        extra.CATEGORIES[cat] = set(extra.CATEGORIES[cat]) - set(REMOVED_COMMANDS)
    extra.CATEGORIES["👪 Familles & gouvernement"] |= {"family"}
    extra.CATEGORIES["🎮 Jeux & activités"] |= {"pileouface", "des", "pfc", "nombre", "quiz", "blackjack", "slots"}
    extra.CATEGORIES["💰 Économie"] |= {"setballon", "ballonaward", "ballonresolve", "ballonstatus", "famdues"}

    def add(name, **kw):
        def deco(fn):
            return bot.command(name=name, **kw)(fn)
        return deco

    # ── Familles ────────────────────────────────────────────────────────────────
    @bot.group(name="family", aliases=["famille", "fam"], invoke_without_command=True,
               help="Famille : create | invite | leave | kick | promote | demote | chef | deposit | withdraw | top | info")
    async def family(ctx):
        e, err = with_db(lambda db: (lambda f: family_embed(db, ctx.guild.id, f["family_id"]) if f else None)(
            fam.family_of(db, ctx.guild.id, ctx.author.id)))
        if err:
            return await ctx.send(explain(err))
        if e is None:
            return await ctx.send("👪 Tu n'as pas de famille. `!family create` (4 500 Argent) ou attends une invitation.")
        await ctx.send(embed=e, allowed_mentions=discord.AllowedMentions.none())

    @family.command(name="create")
    async def family_create(ctx):
        view = FamilyCreateView(ctx.author.id)
        view.message = await ctx.send(embed=embed("👪 Créer une famille", f"Coût : {money(fam.CREATE_COST)}. Le nom est demandé dans un formulaire."), view=view)

    @family.command(name="info")
    async def family_info(ctx, *, name: str = ""):
        def go(db):
            if name:
                f = db.execute("SELECT * FROM eco_families WHERE guild_id=? AND name_key=?", (ctx.guild.id, " ".join(name.split()).casefold())).fetchone()
            else:
                f = fam.family_of(db, ctx.guild.id, ctx.author.id)
            return family_embed(db, ctx.guild.id, f["family_id"]) if f else None
        e, err = with_db(go)
        await (ctx.send(embed=e, allowed_mentions=discord.AllowedMentions.none()) if e else ctx.send(explain(err) if err else "👪 Famille introuvable."))

    @family.command(name="invite")
    async def family_invite(ctx, member: discord.Member):
        if member.bot:
            return await ctx.send("❄ Cible invalide.")
        res, err = with_db(lambda db: fam.invite(db, ctx.guild.id, ctx.author.id, member.id))
        if err:
            return await ctx.send(explain(err))
        await ctx.send(f"{member.mention}, **{ctx.author.display_name}** t'invite dans la famille **{res['family']}**.",
                       view=InviteView(member.id), allowed_mentions=discord.AllowedMentions(users=[member]))

    @family.command(name="leave")
    async def family_leave(ctx):
        name, err = with_db(lambda db: fam.leave(db, ctx.guild.id, ctx.author.id))
        await ctx.send(explain(err) if err else f"👋 Tu as quitté **{name}**.")

    @family.command(name="kick")
    async def family_kick(ctx, member: discord.Member):
        _, err = with_db(lambda db: fam.kick(db, ctx.guild.id, ctx.author.id, member.id))
        await ctx.send(explain(err) if err else f"✅ {member.mention} a été retiré(e).", allowed_mentions=discord.AllowedMentions.none())

    @family.command(name="promote")
    async def family_promote(ctx, member: discord.Member):
        _, err = with_db(lambda db: fam.set_grade(db, ctx.guild.id, ctx.author.id, member.id, "majeur"))
        await ctx.send(explain(err) if err else f"⭐ {member.mention} est maintenant **Majeur**.", allowed_mentions=discord.AllowedMentions.none())

    @family.command(name="demote")
    async def family_demote(ctx, member: discord.Member):
        _, err = with_db(lambda db: fam.set_grade(db, ctx.guild.id, ctx.author.id, member.id, "membre"))
        await ctx.send(explain(err) if err else f"✅ {member.mention} est redevenu membre.", allowed_mentions=discord.AllowedMentions.none())

    @family.command(name="chef")
    async def family_chef(ctx, member: discord.Member):
        _, err = with_db(lambda db: fam.transfer_leadership(db, ctx.guild.id, ctx.author.id, member.id))
        await ctx.send(explain(err) if err else f"👑 {member.mention} dirige désormais la famille.", allowed_mentions=discord.AllowedMentions.none())

    @family.command(name="deposit")
    async def family_deposit(ctx, amount: int):
        bal, err = with_db(lambda db: fam.deposit(db, ctx.guild.id, ctx.author.id, amount, op_id=f"famdep:{ctx.message.id}"))
        await ctx.send(explain(err) if err else f"🏦 Dépôt effectué. Caisse : {money(bal)}.")

    @family.command(name="withdraw")
    async def family_withdraw(ctx, amount: int):
        bal, err = with_db(lambda db: fam.withdraw(db, ctx.guild.id, ctx.author.id, amount, op_id=f"famwd:{ctx.message.id}"))
        await ctx.send(explain(err) if err else f"🏦 Retrait effectué. Caisse : {money(bal)}.")

    @family.command(name="top")
    async def family_top(ctx):
        def go(db):
            metric = params.get(db, ctx.guild.id, "best_family_metric") or "balance"
            return metric, fam.ranking(db, ctx.guild.id, metric)[:10]
        out, err = with_db(go)
        if err:
            return await ctx.send(explain(err))
        metric, rows = out
        text = "\n".join(f"**{i}.** {r['name']} — caisse {_ef().fmt(r['balance'])} · {r['members']} membre(s) · {r['popularity']} pts"
                         for i, r in enumerate(rows, 1))
        await ctx.send(embed=embed("🏆 Classement des familles", (text or "Aucune famille.") + f"\n*Tri : {metric}*"))

    @add("famdues", help="w.famdues : applique l'intervalle de cotisation aux familles existantes (après ecoset).")
    async def famdues(ctx):
        if not owner_ok(ctx):
            return await ctx.send(ef.q("no_perm"))
        _, err = with_db(lambda db: fam.start_dues(db, ctx.guild.id))
        await ctx.send(explain(err) if err else "✅ Cotisations replanifiées selon `family_dues_interval_s`.")

    # ── Ballon d'Or : configuration et propriétaire ───────────────────────────────────
    @add("setballon", help="Configurer le salon du Ballon d'Or (et le rôle de finaliste). <#salon> [@rôle]")
    async def setballon(ctx, channel: discord.TextChannel, role: discord.Role | None = None):
        if not admin_ok(ctx):
            return await ctx.send(ef.q("no_perm"))
        _, err = with_db(lambda db: ballon.configure(db, ctx.guild.id, channel.id, role.id if role else None))
        await ctx.send(explain(err) if err else f"🏆 Ballon d'Or configuré dans {channel.mention}. Annonce 5 jours avant le début du mois.")

    @add("ballonstatus", help="w.ballonstatus : état du dernier événement.")
    async def ballonstatus(ctx):
        if not owner_ok(ctx):
            return await ctx.send(ef.q("no_perm"))
        def go(db):
            ev = db.execute("SELECT * FROM eco_ballon_events WHERE guild_id=? ORDER BY event_id DESC LIMIT 1", (ctx.guild.id,)).fetchone()
            return ballon.owner_summary(db, ev["event_id"]) | {"event_id": ev["event_id"]} if ev else None
        res, err = with_db(go)
        await ctx.send(explain(err) if err else (f"```json\n{json.dumps(res, ensure_ascii=False, indent=1)}\n```" if res else "Aucun événement."))

    @add("ballonaward", help="w.ballonaward <événement> <distinction> <@membre | nom de famille>")
    async def ballonaward(ctx, event_id: int, distinction: str, *, target: str):
        if not owner_ok(ctx):
            return await ctx.send(ef.q("no_perm"))
        distinction = next((d for d in ballon.DISTINCTIONS if d.casefold().replace("'", "") == distinction.casefold().replace("'", "").replace("_", " ")), distinction)
        def go(db):
            if distinction == "Meilleure famille":
                f = db.execute("SELECT family_id FROM eco_families WHERE guild_id=? AND name_key=?", (ctx.guild.id, " ".join(target.split()).casefold())).fetchone()
                if not f:
                    raise s.NotAvailable("Famille introuvable.")
                return ballon.award(db, event_id, distinction, family_id=f["family_id"])
            digits = "".join(ch for ch in target if ch.isdigit())
            return ballon.award(db, event_id, distinction, user_id=int(digits))
        _, err = with_db(go)
        await ctx.send(explain(err) if err else f"🏆 **{distinction}** attribuée.")

    @add("ballonresolve", help="w.ballonresolve <événement> <5 identifiants de finalistes> (égalité persistante)")
    async def ballonresolve(ctx, event_id: int, *ids: int):
        if not owner_ok(ctx):
            return await ctx.send(ef.q("no_perm"))
        _, err = with_db(lambda db: ballon.resolve(db, event_id, list(ids)))
        await ctx.send(explain(err) if err else "✅ Finalistes fixés.")

    # ── Mini-jeux ─────────────────────────────────────────────────────────────────────
    async def launch(ctx, game, runner, invited):
        humans, bots = await run_lobby(ctx, game, invited)
        ids = [m.id for m in humans]
        game_id, err = with_db(lambda db: games.start(db, ctx.guild.id, ids, game))
        if err:
            return await ctx.send(explain(err))
        try:
            summary, winners = await runner(ctx, humans, bots)
        except Exception as exc:                         # une partie plantée ne doit rien verser ni bloquer les joueurs
            print("minigame:", repr(exc))
            with_db(lambda db: games.release(db, game_id))
            return await ctx.send("❄ La partie a été interrompue (aucune récompense).")
        out, err = with_db(lambda db: games.finish(db, ctx.guild.id, game_id, game, ids + [games.BOT] * bots, winners))
        names = ", ".join(("🤖 Bot" if w == games.BOT else f"<@{w}>") for w in winners) or "personne (égalité)"
        reward = ""
        if out and out["reward"]:
            reward = (f"\n🎁 Récompense fixe : {money(out['reward']['amount'], out['reward']['type'])} pour "
                      + (", ".join(f"<@{u}>" for u in out["paid"]) or "personne (délai anti-farm ou bot)"))
        elif out:
            reward = "\n*Aucune récompense configurée pour les mini-jeux (`game_reward`).*"
        await ctx.send(embed=embed(f"🏁 {game} — résultat", f"{summary}\n**Gagnant(s) :** {names}{reward}"),
                       allowed_mentions=discord.AllowedMentions.none())

    BOT_IDS = lambda n: [-(i + 1) for i in range(n)]       # identifiants internes des bots d'une partie

    def label(uid):
        return "🤖 Bot" if uid <= 0 else f"<@{uid}>"

    async def run_coin(ctx, humans, bots):
        rng = random.Random()
        picks = await collect(ctx, humans, "🪙 Pile ou face", "Choisis ton camp.", [("Pile", "pile"), ("Face", "face")])
        picks = {u: p for u, p in picks.items()} | {b: rng.choice(["pile", "face"]) for b in BOT_IDS(bots)}
        result, winners = games.coin(picks, rng)
        return f"Résultat : **{result}**", [w if w > 0 else games.BOT for w in winners]

    async def run_dice(ctx, humans, bots):
        rng = random.Random()
        players = [m.id for m in humans] + BOT_IDS(bots)
        rolls, winners = games.dice(players, rng)
        text = "\n".join(f"{label(u)} : 🎲 **{r}**" for u, r in rolls.items())
        return text, [w if w > 0 else games.BOT for w in winners]

    async def run_rps(ctx, humans, bots):
        rng = random.Random()
        picks = await collect(ctx, humans, "✊ Pierre · Feuille · Ciseaux", "Choisis en secret (une seule réponse).",
                              [("Pierre", "pierre"), ("Feuille", "feuille"), ("Ciseaux", "ciseaux")])
        picks = dict(picks) | {b: rng.choice(games.RPS) for b in BOT_IDS(bots)}
        winners = games.rps(picks)
        text = "\n".join(f"{label(u)} : **{p}**" for u, p in picks.items())
        return text + ("" if winners else "\nÉgalité."), [w if w > 0 else games.BOT for w in winners]

    async def run_number(ctx, humans, bots):
        rng = random.Random()
        view = NumberView(humans)
        msg = await ctx.send(embed=embed("🔢 Devinette", "Un nombre secret entre **1 et 100**. Le plus proche gagne.\nTemps : **30 s**"), view=view)
        try:
            await asyncio.wait_for(view.done.wait(), 30)
        except asyncio.TimeoutError:
            pass
        for c in view.children:
            c.disabled = True
        try:
            await msg.edit(view=view)
        except discord.HTTPException:
            pass
        guesses = dict(view.guesses) | {b: rng.randint(1, 100) for b in BOT_IDS(bots)}
        secret, winners = games.guess(guesses, rng)
        text = f"Nombre secret : **{secret}**\n" + "\n".join(f"{label(u)} : {v}" for u, v in guesses.items())
        return text, [w if w > 0 else games.BOT for w in winners]

    async def run_quiz(ctx, humans, bots):
        rng = random.Random()
        q = games.quiz_question(rng)
        picks = await collect(ctx, humans, "❓ Quiz", q["question"], [(o, str(i)) for i, o in enumerate(q["options"])], timeout=20)
        picks = dict(picks) | {b: str(rng.randrange(len(q["options"]))) for b in BOT_IDS(bots)}
        winners = [u for u, v in picks.items() if int(v) == q["answer"]]
        return f"Bonne réponse : **{q['options'][q['answer']]}**", [w if w > 0 else games.BOT for w in winners]

    async def run_blackjack(ctx, humans, bots):
        rng = random.Random()
        view = BlackjackView(humans, rng)
        for b in BOT_IDS(bots):
            hand = [view.deck.pop(), view.deck.pop()]
            while games.hand_value(hand) < 17:
                hand.append(view.deck.pop())
            view.hands[b] = hand
        dealer = [view.deck.pop(), view.deck.pop()]
        msg = await ctx.send(embed=embed("🃏 Blackjack", f"Croupier : {dealer[0]} ❓\nUtilise les boutons (ta main est privée).\nTemps : **45 s**"), view=view)
        try:
            await asyncio.wait_for(view.done.wait(), 45)
        except asyncio.TimeoutError:
            pass
        for c in view.children:
            c.disabled = True
        try:
            await msg.edit(view=view)
        except discord.HTTPException:
            pass
        games.dealer_play(dealer, view.deck)
        winners = games.blackjack_winners(view.hands, dealer)
        text = f"Croupier : {' '.join(map(str, dealer))} = **{games.hand_value(dealer)}**\n" + "\n".join(
            f"{label(u)} : {' '.join(map(str, h))} = **{games.hand_value(h)}**" for u, h in view.hands.items())
        return text, [w if w > 0 else games.BOT for w in winners]

    async def run_slots(ctx, humans, bots):
        rng = random.Random()
        lines, winners = [], []
        for m in humans:
            reels, win = games.slots(rng)
            lines.append(f"{m.mention} : [ {' | '.join(reels)} ] " + ("🎉 **JACKPOT**" if win else ""))
            if win:
                winners.append(m.id)
        for b in BOT_IDS(bots):
            reels, win = games.slots(rng)
            lines.append(f"🤖 Bot : [ {' | '.join(reels)} ] " + ("🎉" if win else ""))
            if win:
                winners.append(games.BOT)
        return "\n".join(lines), winners

    def game_command(name, title, runner, helptxt):
        async def cmd(ctx, *invited: discord.Member):
            await launch(ctx, title, runner, [m for m in invited if not m.bot and m.id != ctx.author.id][:games.MAX_PLAYERS - 1])
        cmd.__name__ = f"game_{name}"
        bot.command(name=name, help=helptxt + " [@invités…] — sans mise, récompense fixe.")(cmd)

    game_command("pileouface", "Pile ou face", run_coin, "Pile ou face.")
    game_command("des", "Dés", run_dice, "Dés : le plus haut total gagne.")
    game_command("pfc", "Pierre-feuille-ciseaux", run_rps, "Pierre-feuille-ciseaux.")
    game_command("nombre", "Devinette", run_number, "Devine le nombre secret.")
    game_command("quiz", "Quiz", run_quiz, "Quiz de culture générale.")
    game_command("blackjack", "Blackjack", run_blackjack, "Blackjack contre le croupier.")
    game_command("slots", "Machine à sous", run_slots, "Machine à sous visuelle.")

    # ── Dettes de cotisation, Ballon d'Or, activité ─────────────────────────────────────────
    previous_setup = bot.setup_hook

    async def setup_hook2():
        if previous_setup:
            await previous_setup()         # crée d'abord les tables (schema.init_db)
        db = ef.connect()
        try:
            fam.import_legacy(db)          # recopie (une fois) les anciennes familles ; ne supprime rien
        finally:
            db.close()
        bot.add_dynamic_items(BallonVoteButton)

    bot.setup_hook = setup_hook2

    @tasks.loop(minutes=10)
    async def dues_loop():
        with_db(lambda db: fam.charge_dues(db))

    async def post(channel_id, **kw):
        channel = bot.get_channel(channel_id)
        if channel is None:
            return None
        try:
            return await channel.send(**kw)
        except discord.HTTPException:
            return None

    def names(guild, ids):
        out = []
        for u in ids:
            m = guild.get_member(u)
            out.append(m.mention if m else f"<@{u}>")
        return ", ".join(out)

    @tasks.loop(minutes=5)
    async def ballon_loop():
        db = ef.connect()
        try:
            for cfg in db.execute("SELECT * FROM eco_ballon_config").fetchall():
                guild = bot.get_guild(cfg["guild_id"])
                if guild is None:
                    continue
                for action, eid in ballon.advance(db, guild.id):
                    ev = ballon.event(db, eid)
                    cands = ballon.candidates(db, eid)
                    if action == "announce":
                        await post(cfg["channel_id"], embed=embed("🏆 Ballon d'Or — annonce", "Huit candidats ont été retenus (sans classement) :\n"
                                   + names(guild, cands) + f"\n\nVote le {ts(ev['vote_start'], 'F')} pendant {params.get(db, guild.id, 'ballon_vote_hours')} h."),
                                   allowed_mentions=discord.AllowedMentions.none())
                    elif action == "vote_open":
                        view = discord.ui.View(timeout=None)
                        view.add_item(BallonVoteButton(eid))
                        msg = await post(cfg["channel_id"], embed=embed("🗳️ Le vote est ouvert !", f"Choisis jusqu'à {ballon.FINALISTS} finalistes parmi :\n"
                                         + names(guild, cands) + f"\nClôture {ts(ev['vote_end'])}."), view=view,
                                         allowed_mentions=discord.AllowedMentions.none())
                        if msg:
                            with s.transaction(db):
                                db.execute("UPDATE eco_ballon_events SET vote_msg_id=? WHERE event_id=?", (msg.id, eid))
                    elif action in ("vote_closed", "needs_decision"):
                        if action == "vote_closed":
                            for uid in ballon.finalists(db, eid):
                                member = guild.get_member(uid)
                                role = guild.get_role(cfg["finalist_role_id"]) if cfg["finalist_role_id"] else None
                                if member and role:
                                    try:
                                        await member.add_roles(role, reason="Finaliste Ballon d'Or")
                                    except discord.HTTPException:
                                        pass
                            await post(cfg["channel_id"], content="🗳️ Vote clos. Résultats dans 3 jours dans le journal.")
                        else:
                            if ef.OWNER_ID:
                                with s.transaction(db):
                                    db.execute("INSERT INTO eco_outbox (guild_id,user_id,kind,payload,created_at) VALUES (?,?,?,?,?)",
                                               (guild.id, ef.OWNER_ID, "owner_note", json.dumps({"text": f"Ballon d'Or #{eid} : égalité persistante, décision requise (`w.ballonresolve`)."}), int(time.time())))
                    elif action == "results":
                        jid = ef.config_get(db, guild.id, "journal_channel_id")
                        res = {"fin": ballon.finalists(db, eid), "only": ballon.finalist_distinction(db, eid), "awards": ballon.awards(db, eid)}
                        lines = [f"**{a['distinction']}** : " + (names(guild, [a["user_id"]]) if a["user_id"] else f"famille #{a['family_id']}") for a in res["awards"]]
                        lines.append("**Finalistes** : " + names(guild, res["fin"]))
                        await post(int(jid) if jid else cfg["channel_id"], embed=embed(f"🏆 Ballon d'Or — {ev['month']}", "\n".join(lines)),
                                   allowed_mentions=discord.AllowedMentions.none())
                        if ef.OWNER_ID:
                            summary = ballon.owner_summary(db, eid)
                            with s.transaction(db):
                                db.execute("INSERT INTO eco_outbox (guild_id,user_id,kind,payload,created_at) VALUES (?,?,?,?,?)",
                                           (guild.id, ef.OWNER_ID, "owner_note", json.dumps({"text": "Résumé Ballon d'Or (sans noms) : " + json.dumps(summary, ensure_ascii=False)}), int(time.time())))
                for done in ballon.deliver_rewards(db, guild.id):
                    member = guild.get_member(done["user_id"])
                    if member:
                        try:
                            await member.send(embed=embed("🎁 BOX Ballon d'Or", "Tu reçois une récompense du Ballon d'Or !"))
                        except discord.HTTPException:
                            pass
        except Exception as exc:
            print("ballon_loop:", repr(exc))
        finally:
            db.close()

    @bot.listen("on_message")
    async def ballon_messages(message: discord.Message):
        if message.author.bot or message.guild is None or not message.content:
            return
        if message.content[:1] in ("!", "+") or message.content.lower().startswith("w."):
            return
        key = (message.guild.id, message.author.id)
        nowm = time.monotonic()
        if nowm - _activity_seen.get(key, 0) < 10:
            return
        _activity_seen[key] = nowm
        with_db(lambda db: ballon.track_activity(db, message.guild.id, message.author.id, messages=1))

    @tasks.loop(seconds=60)
    async def activity_voice_loop():
        db = ef.connect()
        try:
            for guild in bot.guilds:
                for vc in guild.voice_channels:
                    if vc == guild.afk_channel:
                        continue
                    for m in vc.members:
                        if not m.bot and not m.voice.self_deaf:
                            ballon.track_activity(db, guild.id, m.id, voice_minutes=1)
        except Exception as exc:
            print("activity_voice_loop:", repr(exc))
        finally:
            db.close()

    @bot.listen("on_member_join")
    async def restore_finalist_roles(member: discord.Member):
        role_ids, _ = with_db(lambda db: ballon.roles_for_member(db, member.guild.id, member.id))
        for rid in role_ids or []:
            role = member.guild.get_role(rid)            # on ne recrée jamais un rôle supprimé
            if role:
                try:
                    await member.add_roles(role, reason="Restauration rôle finaliste Ballon d'Or")
                except discord.HTTPException:
                    pass

    @bot.listen("on_ready")
    async def start_loops2():
        for loop in (dues_loop, ballon_loop, activity_voice_loop):
            if not loop.is_running():
                loop.start()


_activity_seen: dict[tuple[int, int], float] = {}
