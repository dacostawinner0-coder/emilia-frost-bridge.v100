"""WINNERMUSK : catalogue permanent des 21 articles du cahier, avec ID et prix en Frost.

Remplace les 7 anciens articles (payés avec l'ancien portefeuille) de `!winner` et
`!winnerbuy`. Les articles viennent de l'économie (mêmes objets que WINNESTORE), donc
ils vont dans l'inventaire de l'économie (`!sac`).

COMMANDES
  !winner [id]                catalogue complet (par catégorie) ou fiche d'un article.
  !winnerbuy <id>             acheter un article, avec confirmation. Paiement en Frost.
  w.winneprice <id|clé> <prix_frost> [stock_par_cycle]   (propriétaire) change un prix.

DÉCISIONS
  • Chaque article a un ID fixe, jamais réutilisé (1 à 21 aujourd'hui).
  • Prix de départ choisis pour être très élevés (voir DEFAULT_PRICES) ; ils ne sont
    écrits que si l'article n'a pas encore de prix, donc rien n'écrase ce que tu règles.
  • L'achat ici ne dépend pas de la rotation de 4 h de !winnestore (catalogue permanent).
  • Un double clic ne débite qu'une fois ; la prison bloque l'achat comme le reste.
"""
from __future__ import annotations

import time
import uuid

import discord

# Prix de départ (Frost). 1 Frost = 650 Argent.
DEFAULT_PRICES = {
    "galaxy_a15": 3_500, "redmi_note_13": 5_000, "toyota_corolla": 9_000, "vw_golf": 10_500,
    "peugeot_208": 12_000, "studio": 14_000, "pavillon_banlieue": 18_000,
    "galaxy_z_fold_6": 30_000, "iphone_16_pro_max": 40_000, "nissan_skyline_r34": 60_000,
    "porsche_911_gt3_rs": 80_000, "chalet_montagne": 110_000, "villa_piscine": 140_000,
    "vertu_cobra": 150_000, "iphone_2g": 200_000, "ferrari_250_gto": 350_000,
    "bugatti_voiture_noire": 500_000, "villa_leopolda": 650_000, "palais_versailles": 1_000_000,
    "winphone_royal_4x": 800_000, "tesla_sparkx": 1_500_000,
}
CATEGORY_ICON = {"Supercars": "🏎️", "Maisons": "🏠", "Téléphones": "📱"}
RARITY_ICON = {"Commun": "⚪", "Rare": "🔵", "Mythique": "🟣", "Légendaire": "🟡"}
CATEGORY_ORDER = ["Supercars", "Maisons", "Téléphones"]


def money(n: int) -> str:
    return f"{int(n):,}".replace(",", " ") + " Frost"


def apply(extra) -> None:
    ef = extra.ef
    bot = extra.bot
    connect = extra.connect
    from economy_v2 import catalog, service

    state = {"seeded": False}

    def ensure(db) -> bool:
        """IDs fixes et prix de départ. Renvoie False si l'économie n'est pas encore prête."""
        try:
            db.execute("CREATE TABLE IF NOT EXISTS wm_ids (item_key TEXT PRIMARY KEY, id INTEGER UNIQUE NOT NULL)")
            have = {r[0] for r in db.execute("SELECT item_key FROM eco_items WHERE source='winnestore'").fetchall()}
        except Exception:
            return False
        if not have:
            return False
        ids = {r[0]: r[1] for r in db.execute("SELECT item_key, id FROM wm_ids").fetchall()}
        nxt = max(ids.values(), default=0) + 1
        for key, *_ in catalog.WINNESTORE_ITEMS:
            if key in have and key not in ids:
                db.execute("INSERT INTO wm_ids (item_key, id) VALUES (?,?)", (key, nxt))
                nxt += 1
        for key, price in DEFAULT_PRICES.items():
            db.execute("UPDATE eco_items SET price_frost=?, price_status='provisoire' "
                       "WHERE item_key=? AND source='winnestore' AND price_frost IS NULL", (price, key))
        db.commit()
        state["seeded"] = True
        return True

    def rows(db):
        return db.execute(
            "SELECT w.id, e.item_key, e.name, e.category, e.rarity, e.price_frost FROM wm_ids w "
            "JOIN eco_items e ON e.item_key=w.item_key WHERE e.source='winnestore' AND e.active=1 "
            "ORDER BY w.id").fetchall()

    def resolve(db, ref: str):
        """Article par ID numérique, clé ou nom exact."""
        ref = ref.strip()
        for r in rows(db):
            if (ref.isdigit() and r["id"] == int(ref)) or ref.lower() in (r["item_key"], r["name"].lower()):
                return r
        return None

    def buy_item(db, guild_id, user_id, item_key, op_id):
        now = int(time.time())
        with service.transaction(db):
            service.claim_op(db, op_id, guild_id, user_id, "winner_buy", now)
            service.assert_free(db, guild_id, user_id, now)
            item = service.item_info(db, item_key)
            if (not item or item["source"] != "winnestore" or not item["active"]
                    or item["price_frost"] is None):
                raise service.NotAvailable("Cet article n'est pas en vente (prix non défini).")
            price = int(item["price_frost"])
            service._adjust(db, guild_id, user_id, service.FROST, -price, "winnerbuy", item_key, now)
            service._add_item(db, guild_id, user_id, item_key, 1)
            service._quest_progress(db, guild_id, user_id, "buy", 1, now)
            service._journal(db, guild_id, user_id, f"Achat WINNERMUSK {item_key} ({price} Frost)", now)
        return {"name": item["name"], "price": price}

    class ConfirmBuy(discord.ui.View):
        def __init__(self, author_id, guild_id, item):
            super().__init__(timeout=60)
            self.author_id, self.guild_id, self.item = author_id, guild_id, item
            self.op_id = f"winner:{uuid.uuid4().hex}"
            self.done = False
            self.message = None

        async def interaction_check(self, interaction):
            if interaction.user.id != self.author_id:
                await interaction.response.send_message("❄ Ce n'est pas ta commande.", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="Confirmer l'achat", style=discord.ButtonStyle.success)
        async def confirm(self, interaction, button):
            if self.done:
                await interaction.response.send_message("❄ Achat déjà traité.", ephemeral=True)
                return
            self.done = True
            db = connect()
            try:
                result = buy_item(db, self.guild_id, self.author_id, self.item["item_key"], self.op_id)
                text = (f"✅ **{result['name']}** acheté pour **{money(result['price'])}**. "
                        f"Il est dans ton inventaire (`!sac`).")
            except service.EconomyError as ex:
                text = f"❄ {ex}"
            except Exception as ex:
                text = "❄ Achat impossible pour le moment."
                print(f"winnerbuy: {type(ex).__name__}: {ex}", flush=True)
            finally:
                db.close()
            for child in self.children:
                child.disabled = True
            await interaction.response.edit_message(content=text, embed=None, view=self)
            self.stop()

        @discord.ui.button(label="Annuler", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            self.done = True
            for child in self.children:
                child.disabled = True
            await interaction.response.edit_message(content="Achat annulé.", embed=None, view=self)
            self.stop()

        async def on_timeout(self):
            self.done = True
            for child in self.children:
                child.disabled = True
            if self.message is not None:
                try:
                    await self.message.edit(content="⌛ Confirmation expirée.", embed=None, view=self)
                except discord.HTTPException:
                    pass

    async def not_ready(ctx):
        await ctx.send("❄ La boutique n'est pas encore prête, réessaie dans un instant.")

    for name in ("winner", "winnerbuy", "winneprice"):
        bot.remove_command(name)

    @bot.listen("on_ready")
    async def _seed_on_ready():
        db = connect()
        try:
            ensure(db)
        finally:
            db.close()

    @bot.command(name="winner", aliases=["winnerstore", "winnermusk"],
                 help="Catalogue WINNERMUSK (21 articles, achat par ID). [id]")
    async def winner(ctx, ref: str = ""):
        db = connect()
        try:
            if not ensure(db):
                return await not_ready(ctx)
            items = rows(db)
            if ref:
                it = resolve(db, ref)
                if it is None:
                    return await ctx.send("❄ Article introuvable. `!winner` affiche le catalogue.")
                price = money(it["price_frost"]) if it["price_frost"] else "prix non défini"
                return await ctx.send(embed=ef.frost_embed(
                    title=f"{CATEGORY_ICON.get(it['category'], '👑')} #{it['id']} — {it['name']}",
                    desc=f"Catégorie : **{it['category']}**\nRareté : {RARITY_ICON.get(it['rarity'], '')} **{it['rarity']}**\n"
                         f"Prix : **{price}**\n\nAcheter : `!winnerbuy {it['id']}`", color=ef.ICE))
        finally:
            db.close()
        sections = []
        for cat in CATEGORY_ORDER:
            lines = []
            for it in items:
                if it["category"] != cat:
                    continue
                price = money(it["price_frost"]) if it["price_frost"] else "—"
                lines.append(f"`#{it['id']:>2}` {RARITY_ICON.get(it['rarity'], '')} **{it['name']}** — {price}")
            if lines:
                sections.append(f"**{CATEGORY_ICON.get(cat, '')} {cat}**\n" + "\n".join(lines))
        await ctx.send(embed=ef.frost_embed(
            title="👑 WINNERMUSK — catalogue",
            desc="Paiement en **Frost**. Acheter : `!winnerbuy <id>` · Détail : `!winner <id>`\n\n" + "\n\n".join(sections),
            color=ef.ICE))

    @bot.command(name="winnerbuy", help="Acheter un article WINNERMUSK avec des Frost. <id>")
    async def winnerbuy(ctx, ref: str = ""):
        if ctx.guild is None:
            return
        if not ref:
            return await ctx.send("❄ Utilisation : `!winnerbuy <id>` (les ID sont dans `!winner`).")
        db = connect()
        try:
            if not ensure(db):
                return await not_ready(ctx)
            it = resolve(db, ref)
        finally:
            db.close()
        if it is None:
            return await ctx.send("❄ Article introuvable. Utilise l'ID affiché dans `!winner`.")
        if it["price_frost"] is None:
            return await ctx.send("❄ Cet article n'a pas encore de prix.")
        view = ConfirmBuy(ctx.author.id, ctx.guild.id, it)
        view.message = await ctx.send(
            embed=ef.frost_embed(title="🛒 Confirmer l'achat",
                                 desc=f"**#{it['id']} — {it['name']}**\nPrix : **{money(it['price_frost'])}**",
                                 color=ef.ICE), view=view)

    @bot.command(name="winneprice", help="w.winneprice <id|clé> <prix_frost> [stock_par_cycle] (propriétaire)")
    async def winneprice(ctx, ref: str, price: int, stock: int = None):
        if ctx.author.id != ef.OWNER_ID:
            return await ctx.send(ef.q("no_perm"))
        if price <= 0:
            return await ctx.send("❄ Le prix doit être positif.")
        db = connect()
        try:
            if not ensure(db):
                return await not_ready(ctx)
            it = resolve(db, ref)
            if it is None:
                return await ctx.send("❄ Article introuvable (ID, clé ou nom exact).")
            service.set_store_price(db, it["item_key"], price, stock)
        finally:
            db.close()
        await ctx.send(f"✅ **#{it['id']} {it['name']}** : **{money(price)}**.")

    extra._winner = {"ensure": ensure, "rows": rows, "buy_item": buy_item, "resolve": resolve}
