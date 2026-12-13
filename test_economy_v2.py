"""Tests de la couche de services économiques v2 (sqlite3 pur, sans Discord)."""
from __future__ import annotations

import json
import random
import sqlite3
import threading

import pytest

from economy_v2 import catalog, params, schema, service as s

G, A, B, C = 1, 100, 200, 300
LEGACY = [
    """CREATE TABLE users (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        wallet INTEGER NOT NULL DEFAULT 0 CHECK (wallet >= 0), bank INTEGER NOT NULL DEFAULT 0 CHECK (bank >= 0),
        xp INTEGER NOT NULL DEFAULT 0, level INTEGER NOT NULL DEFAULT 1, job TEXT,
        PRIMARY KEY (guild_id, user_id))""",
    """CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL, action TEXT NOT NULL, amount INTEGER NOT NULL, created_at INTEGER NOT NULL)""",
    """CREATE TABLE prison (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL, reason TEXT, by_id INTEGER, started_at INTEGER NOT NULL,
        released_at INTEGER NOT NULL, released INTEGER NOT NULL DEFAULT 0)""",
]


def connect(path):
    db = sqlite3.connect(path, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    return db


@pytest.fixture
def path(tmp_path):
    p = str(tmp_path / "eco.db")
    db = connect(p)
    for stmt in LEGACY:
        db.execute(stmt)
    schema.init_db(db, p)
    db.close()
    return p


@pytest.fixture
def db(path):
    d = connect(path)
    yield d
    d.close()


def give(db, user, **cur):
    for c, amt in cur.items():
        s.adjust(db, G, user, c, amt, "test")


def setp(db, key, value, guild=G):
    params.set_(db, guild, key, value)


# ── Conversion ────────────────────────────────────────────────────────────────
def test_conversion_both_directions_exact(db):
    give(db, A, argent=2000)
    r = s.convert(db, G, A, "argent_to_frost", 2000)
    assert (r["debited"], r["credited"]) == (1950, 3)              # 650 Argent = 1 Frost, reste non débité
    b = s.balances(db, G, A)
    assert (b["argent"], b["frost"]) == (50, 3)
    r = s.convert(db, G, A, "frost_to_argent", 2)
    assert (r["debited"], r["credited"]) == (2, 1300)
    b = s.balances(db, G, A)
    assert (b["argent"], b["frost"]) == (1350, 1)
    n = db.execute("SELECT COUNT(*) FROM eco_tx WHERE kind LIKE 'convert%'").fetchone()[0]
    assert n == 4                                                    # historique créé


def test_conversion_rejects_negative_and_insufficient(db):
    give(db, A, argent=100)
    for bad in (0, -5):
        with pytest.raises(s.EconomyError):
            s.convert(db, G, A, "argent_to_frost", bad)
    with pytest.raises(s.EconomyError):
        s.convert(db, G, A, "argent_to_frost", 100)                 # < 650
    with pytest.raises(s.InsufficientFunds):
        s.convert(db, G, A, "frost_to_argent", 1)
    assert s.balances(db, G, A)["argent"] == 100


def test_conversion_double_click_is_idempotent(db):
    give(db, A, argent=5000)
    s.convert(db, G, A, "argent_to_frost", 1300, op_id="click-1")
    with pytest.raises(s.DuplicateOperation):
        s.convert(db, G, A, "argent_to_frost", 1300, op_id="click-1")
    assert s.balances(db, G, A)["frost"] == 2


# ── Transferts ────────────────────────────────────────────────────────────────
def test_transfer_atomic_and_guards(db):
    give(db, A, argent=100)
    with pytest.raises(s.InsufficientFunds):
        s.transfer(db, G, A, B, 101)
    assert s.balances(db, G, B)["argent"] == 0
    with pytest.raises(s.InvalidTarget):
        s.transfer(db, G, A, A, 10)
    s.transfer(db, G, A, B, 40)
    assert (s.balances(db, G, A)["argent"], s.balances(db, G, B)["argent"]) == (60, 40)


# ── Prison ────────────────────────────────────────────────────────────────────
def test_prison_blocks_activities_but_not_transfers(db):
    give(db, A, argent=500, frost=5000)
    s.jail(db, G, A, "test", now=1000)
    with pytest.raises(s.Jailed):
        s.buy_job(db, G, A, "mineur", now=1500)
    with pytest.raises(s.Jailed):
        s.claim_job(db, G, A, now=1500)
    s.transfer(db, G, A, B, 100, now=1500)                           # transfert autorisé
    assert s.balances(db, G, B)["argent"] == 100
    s.buy_job(db, G, A, "mineur", now=1000 + catalog.PRISON_SECONDS + 1)  # libéré après 2 h


def test_prison_survives_restart(path):
    d1 = connect(path)
    s.jail(d1, G, A, "x", now=5000)
    d1.close()
    d2 = connect(path)                                               # « redémarrage »
    assert s.jail_release_at(d2, G, A, now=5000 + 60) == 5000 + 7200
    assert s.jail_release_at(d2, G, A, now=5000 + 7201) is None


def test_legacy_prison_table_is_honoured(db):
    db.execute("INSERT INTO prison (guild_id,user_id,started_at,released_at) VALUES (?,?,?,?)", (G, A, 10, 9999))
    db.commit()
    assert s.jail_release_at(db, G, A, now=100) == 9999


# ── Métiers ────────────────────────────────────────────────────────────────────
def test_buy_job_replaces_and_keeps_cooldowns(db):
    give(db, A, frost=10000, flocons=20000)
    s.buy_job(db, G, A, "mineur", now=100)
    s.set_job_claim(db, "mineur", 3600, 10, 10)
    s.set_job_claim(db, "marchand", 7200, 5, 5)
    s.claim_job(db, G, A, now=200)
    before = s.cooldown_remaining(db, G, A, "claim:mineur", now=300)
    assert before > 0
    s.buy_job(db, G, A, "marchand", now=300)
    assert s.job_of(db, G, A) == "marchand"
    assert s.cooldown_remaining(db, G, A, "claim:mineur", now=300) == before   # pas de reset abusif
    assert s.balances(db, G, A)["frost"] == 10000 - 300 - 700
    with pytest.raises(s.EconomyError):
        s.buy_job(db, G, A, "marchand", now=301)                     # déjà actif
    assert db.execute("SELECT job FROM users WHERE user_id=?", (A,)).fetchone()[0] == "marchand"


def test_papa_noel_costs_flocons_only(db):
    give(db, A, frost=99999)
    with pytest.raises(s.InsufficientFunds):
        s.buy_job(db, G, A, "papa_noel")
    give(db, A, flocons=12000)
    s.buy_job(db, G, A, "papa_noel")
    assert s.balances(db, G, A)["flocons"] == 0


def test_claim_twice_quickly_only_one_valid(db):
    give(db, A, frost=500)
    s.buy_job(db, G, A, "mineur", now=10)
    s.set_job_claim(db, "mineur", 3600, 50, 50)
    assert s.claim_job(db, G, A, now=20)["amount"] == 50
    with pytest.raises(s.OnCooldown):
        s.claim_job(db, G, A, now=21)
    assert s.balances(db, G, A)["argent"] == 50


def test_claim_unconfigured_does_not_consume_cooldown(db):
    give(db, A, frost=500)
    s.buy_job(db, G, A, "mineur", now=10)
    with pytest.raises(params.NotConfigured):
        s.claim_job(db, G, A, now=20)
    assert s.cooldown_remaining(db, G, A, "claim:mineur", now=21) == 0


def test_cooldown_survives_restart(path):
    d1 = connect(path)
    give(d1, A, frost=500)
    s.buy_job(d1, G, A, "mineur", now=10)
    s.set_job_claim(d1, "mineur", 5 * 3600, 5, 5)
    s.claim_job(d1, G, A, now=100)
    d1.close()
    d2 = connect(path)
    with pytest.raises(s.OnCooldown):
        s.claim_job(d2, G, A, now=200)
    assert s.claim_job(d2, G, A, now=100 + 5 * 3600)["amount"] == 5


# ── Assurance+ ────────────────────────────────────────────────────────────────
def test_insurance_pays_half_of_eligible_only(db):
    give(db, A, argent=10000, frost=50)
    setp(db, "assurance_plus_price", 20)
    s.buy_insurance_plus(db, G, A, now=1000)
    assert s.balances(db, G, A)["frost"] == 30
    r = s.charge_expense(db, G, A, 5000, "repair", now=1500)
    assert (r["paid"], r["covered"]) == (2500, 2500)
    r = s.charge_expense(db, G, A, 1000, "purchase", now=1500)       # non admissible : aucune couverture
    assert (r["paid"], r["covered"]) == (1000, 0)
    r = s.charge_expense(db, G, A, 5000, "repair", now=1000 + catalog.INSURANCE_DURATION_SECONDS + 1)
    assert r["covered"] == 0                                         # expirée après 7 jours
    with pytest.raises(s.EconomyError):
        s.buy_insurance_plus(db, G, A, now=1500)                     # pas de cumul


# ── WINNESTORE ─────────────────────────────────────────────────────────────────
def price_all(db, stock=None, n=None):
    keys = [k for k, *_ in catalog.WINNESTORE_ITEMS][: n or None]
    for k in keys:
        s.set_store_price(db, k, 10, stock)


def test_store_rotation_max_four_persisted_and_special_excluded(path):
    d = connect(path)
    price_all(d)
    rng = random.Random(1)
    view = s.store_view(d, G, rng, now=14400 * 5 + 10)
    assert len(view["items"]) == 4
    assert view["next_at"] == 14400 * 6
    assert all(i["item_key"] != "tesla_cybernetique" for i in view["items"])
    again = s.store_view(d, G, random.Random(99), now=14400 * 5 + 9000)   # même cycle -> inchangé
    assert [i["item_key"] for i in again["items"]] == [i["item_key"] for i in view["items"]]
    d.close()
    d2 = connect(path)                                                # redémarrage : rotation persistante
    same = s.store_view(d2, G, random.Random(5), now=14400 * 5 + 9001)
    assert [i["item_key"] for i in same["items"]] == [i["item_key"] for i in view["items"]]
    nxt = s.store_view(d2, G, random.Random(7), now=14400 * 6 + 1)
    assert nxt["next_at"] == 14400 * 7 and len(nxt["items"]) == 4


def test_store_unpriced_items_never_offered(db):
    s.set_store_price(db, "toyota_corolla", 5)
    view = s.store_view(db, G, random.Random(0), now=100)
    assert [i["item_key"] for i in view["items"]] == ["toyota_corolla"]   # « parfois moins » de 4


def test_store_buy_flow_and_insufficient(db):
    s.set_store_price(db, "toyota_corolla", 5, stock=2)
    s.store_view(db, G, random.Random(0), now=100)
    with pytest.raises(s.InsufficientFunds):
        s.store_buy(db, G, A, "toyota_corolla", now=101)
    give(db, A, frost=10)
    s.store_buy(db, G, A, "toyota_corolla", now=102)
    assert s.item_qty(db, G, A, "toyota_corolla") == 1 and s.balances(db, G, A)["frost"] == 5
    with pytest.raises(s.NotAvailable):
        s.store_buy(db, G, A, "bugatti_voiture_noire", now=103)       # pas visible / pas de prix


def test_store_last_item_two_simultaneous_buyers_only_one_wins(path):
    d0 = connect(path)
    s.set_store_price(d0, "toyota_corolla", 5, stock=1)
    s.store_view(d0, G, random.Random(0), now=100)
    for u in (A, B):
        give(d0, u, frost=100)
    d0.close()
    results, barrier = [], threading.Barrier(2)

    def worker(u):
        d = connect(path)
        barrier.wait()
        try:
            s.store_buy(d, G, u, "toyota_corolla", now=101)
            results.append("ok")
        except s.NotAvailable:
            results.append("sold_out")
        finally:
            d.close()

    ts = [threading.Thread(target=worker, args=(u,)) for u in (A, B)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(results) == ["ok", "sold_out"]
    d = connect(path)
    assert d.execute("SELECT SUM(quantity) FROM eco_inventory WHERE item_key='toyota_corolla'").fetchone()[0] == 1
    assert d.execute("SELECT SUM(frost) FROM users").fetchone()[0] == 195


def test_store_double_click_single_transaction_single_delivery(db):
    s.set_store_price(db, "toyota_corolla", 5)
    s.store_view(db, G, random.Random(0), now=100)
    give(db, A, frost=50)
    s.store_buy(db, G, A, "toyota_corolla", now=101, op_id="inter-77")
    with pytest.raises(s.DuplicateOperation):
        s.store_buy(db, G, A, "toyota_corolla", now=101, op_id="inter-77")
    assert s.item_qty(db, G, A, "toyota_corolla") == 1
    assert db.execute("SELECT COUNT(*) FROM eco_tx WHERE kind='winnestore'").fetchone()[0] == 1


# ── Boutique de Noël ───────────────────────────────────────────────────────────
def test_xmas_dog_kibble_rules(db):
    give(db, A, flocons=30000)
    with pytest.raises(s.EconomyError):
        s.xmas_buy(db, G, A, "croquettes_chien")                     # sans chien
    s.xmas_buy(db, G, A, "chien_noel")
    s.xmas_buy(db, G, A, "croquettes_chien")
    with pytest.raises(s.EconomyError):
        s.xmas_buy(db, G, A, "chien_noel")                           # animal exclusif
    assert s.balances(db, G, A)["flocons"] == 30000 - 12000 - 200


def test_special_card_purchase_requires_config_and_does_not_debit(db):
    give(db, A, flocons=9000)
    with pytest.raises(params.NotConfigured):
        s.xmas_buy(db, G, A, "carte_speciale")
    assert s.balances(db, G, A)["flocons"] == 9000


# ── Marché des joueurs ─────────────────────────────────────────────────────────
def test_trade_listing_sale_transfers_item_and_money(db):
    give(db, A, frost=1000)
    s.buy_job(db, G, A, "marchand")
    s.add_item(db, G, A, "toyota_corolla")
    lid = s.listing_create(db, G, A, "toyota_corolla", 300)
    give(db, B, argent=1000)
    res = s.listing_buy(db, G, B, lid)
    assert res["price"] == 300
    assert s.item_qty(db, G, A, "toyota_corolla") == 0 and s.item_qty(db, G, B, "toyota_corolla") == 1
    assert (s.balances(db, G, A)["argent"], s.balances(db, G, B)["argent"]) == (300, 700)
    with pytest.raises(s.NotAvailable):
        s.listing_buy(db, G, C, lid)                                 # déjà vendue


def test_trade_requires_marchand_and_ownership_and_self_buy_blocked(db):
    s.add_item(db, G, A, "x")
    with pytest.raises(s.WrongJob):
        s.listing_create(db, G, A, "x", 10)
    give(db, A, frost=700)
    s.buy_job(db, G, A, "marchand")
    with pytest.raises(s.NotAvailable):
        s.listing_create(db, G, A, "absent", 10)
    lid = s.listing_create(db, G, A, "x", 10)
    give(db, A, argent=50)
    with pytest.raises(s.InvalidTarget):
        s.listing_buy(db, G, A, lid)


def test_trade_invalid_when_seller_lost_item_buyer_not_charged(db):
    give(db, A, frost=700)
    s.buy_job(db, G, A, "marchand")
    s.add_item(db, G, A, "x")
    lid = s.listing_create(db, G, A, "x", 10)
    with s.transaction(db):
        s._remove_item(db, G, A, "x")
    give(db, B, argent=100)
    with pytest.raises(s.NotAvailable):
        s.listing_buy(db, G, B, lid)
    assert s.balances(db, G, B)["argent"] == 100
    assert db.execute("SELECT status FROM eco_market_listings").fetchone()[0] == "invalid"


# ── MARKET du serveur : rollback / remboursement ───────────────────────────────
def test_server_market_refund_on_delivery_failure(db):
    give(db, A, argent=500)
    item = s.server_item_add(db, G, "Rôle VIP", 200, "argent", "role", "123", quantity=1)
    order = s.server_item_buy(db, G, A, item)
    assert s.balances(db, G, A)["argent"] == 300
    with pytest.raises(s.NotAvailable):
        s.server_item_buy(db, G, B, item)                            # stock épuisé
    assert s.server_item_refund(db, order["order_id"], "rôle supprimé") is True
    assert s.balances(db, G, A)["argent"] == 500                     # rien perdu
    assert db.execute("SELECT quantity FROM eco_server_items").fetchone()[0] == 1
    assert s.server_item_refund(db, order["order_id"]) is False      # pas de double remboursement


# ── GÂCHA ──────────────────────────────────────────────────────────────────────
GACHA = [{"type": "flocons", "amount": 10, "weight": 70}, {"type": "flocons", "amount": 100, "weight": 29.9},
         {"type": "item", "key": "chien_noel", "weight": 0.1}]


def test_gacha_table_must_sum_to_100():
    with pytest.raises(params.ParamError):
        params.parse_value("gacha_table", json.dumps([{"type": "flocons", "amount": 10, "weight": 50}]))
    assert params.parse_value("gacha_table", json.dumps(GACHA))


def test_gacha_quota_per_player_and_window_reset(db):
    setp(db, "gacha_table", GACHA)
    give(db, A, frost=100)
    give(db, B, frost=100)
    rng = random.Random(3)
    for i in range(10):
        s.gacha_pull(db, G, A, "frost", rng, now=1000 + i)
    with pytest.raises(s.QuotaReached) as e:
        s.gacha_pull(db, G, A, "frost", rng, now=1100)
    assert e.value.resets_at == 1000 + 7200
    s.gacha_pull(db, G, B, "frost", rng, now=1100)                   # quota individuel
    s.gacha_pull(db, G, A, "frost", rng, now=1000 + 7200)            # nouvelle fenêtre
    assert s.balances(db, G, A)["frost"] == 100 - 11


def test_gacha_payment_rules(db):
    setp(db, "gacha_table", GACHA)
    give(db, A, argent=10**6)
    with pytest.raises(s.EconomyError):
        s.gacha_pull(db, G, A, "argent")                              # jamais d'Argent
    with pytest.raises(s.InsufficientFunds):
        s.gacha_pull(db, G, A, "frost")
    with pytest.raises(s.InsufficientFunds):
        s.gacha_pull(db, G, A, "popularity")
    with s.transaction(db):
        s._add_popularity(db, G, A, 5)
    s.gacha_pull(db, G, A, "popularity", random.Random(0), now=50)
    assert s.popularity(db, G, A) == 3                                # 2 points = 1 tirage


def test_gacha_failed_pull_does_not_consume_quota(db):
    setp(db, "gacha_table", GACHA)
    with pytest.raises(s.InsufficientFunds):
        s.gacha_pull(db, G, A, "frost", now=10)
    assert db.execute("SELECT COUNT(*) FROM eco_gacha").fetchone()[0] == 0


# ── BOX ─────────────────────────────────────────────────────────────────────────
BOX = [{"type": "argent", "amount": 50, "weight": 100}]


def test_box_requires_configuration(db):
    assert s.box_table_ready(db, G) == ["box_table"]
    bid = s.box_create(db, G, 55, now=0)
    with pytest.raises(params.NotConfigured):
        s.box_open(db, G, bid, A)


def test_box_collective_two_simultaneous_clicks_one_winner(path):
    d0 = connect(path)
    setp(d0, "box_table", BOX)
    bid = s.box_create(d0, G, 55, now=0)
    d0.close()
    res, barrier = [], threading.Barrier(2)

    def worker(u):
        d = connect(path)
        barrier.wait()
        try:
            s.box_open(d, G, bid, u, now=5)
            res.append(u)
        except s.NotAvailable:
            pass
        finally:
            d.close()

    ts = [threading.Thread(target=worker, args=(u,)) for u in (A, B)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(res) == 1
    d = connect(path)
    assert d.execute("SELECT SUM(wallet) FROM users").fetchone()[0] == 50


def test_box_single_open_per_guild_and_next_deposit_two_hours(db):
    setp(db, "box_table", BOX)
    b1 = s.box_create(db, G, 55, now=1000)
    b2 = s.box_create(db, G, 55, now=1000 + 7200)                    # l'ancienne non ouverte expire
    assert b1 != b2
    assert db.execute("SELECT COUNT(*) FROM eco_boxes WHERE status='open'").fetchone()[0] == 1
    assert db.execute("SELECT next_at FROM eco_boxes WHERE box_id=?", (b2,)).fetchone()[0] == 1000 + 14400


# ── Cartes spéciales ───────────────────────────────────────────────────────────
def make_card(db, owner=A, reward=None):
    setp(db, "card_default_reward", reward or {"type": "item", "key": "tesla_cybernetique"})
    setp(db, "box_table", [{"type": "card", "weight": 100}])
    bid = s.box_create(db, G, 1, now=0)
    s.box_open(db, G, bid, owner, now=1)
    payload = json.loads(db.execute("SELECT payload FROM eco_outbox WHERE kind='card_dm'").fetchone()[0])
    return payload["code"]


def test_card_single_use_owner_bound_and_tamper_proof(db):
    code = make_card(db)
    with pytest.raises(s.NotAvailable):
        s.redeem_card(db, G, B, code)                                # autre joueur
    r = s.redeem_card(db, G, A, code, now=5)
    assert r == {"type": "item", "key": "tesla_cybernetique"}
    assert s.item_qty(db, G, A, "tesla_cybernetique") == 1
    with pytest.raises(s.NotAvailable):
        s.redeem_card(db, G, A, code, now=6)                         # deuxième utilisation refusée


def test_card_tampered_reward_rejected(db):
    code = make_card(db)
    db.execute("UPDATE eco_cards SET reward=?", (json.dumps({"type": "frost", "amount": 10**9}),))
    db.commit()
    with pytest.raises(s.NotAvailable):
        s.redeem_card(db, G, A, code)
    assert s.balances(db, G, A)["frost"] == 0


def test_card_expiry(db):
    setp(db, "card_valid_days", 1)
    code = make_card(db)
    with pytest.raises(s.NotAvailable):
        s.redeem_card(db, G, A, code, now=1 + 2 * 86400)


# ── Petit Papa Noël ───────────────────────────────────────────────────────────
def test_papa_noel_one_box_per_two_hours(db):
    setp(db, "box_table", BOX)
    give(db, A, flocons=12000)
    s.buy_job(db, G, A, "papa_noel", now=10)
    s.papa_gift(db, G, A, B, now=100)
    assert s.balances(db, G, B)["argent"] == 50
    with pytest.raises(s.OnCooldown):
        s.papa_gift(db, G, A, C, now=100 + 7199)
    s.papa_gift(db, G, A, C, now=100 + 7200)
    with pytest.raises(s.InvalidTarget):
        s.papa_gift(db, G, A, A, now=100 + 20000)


# ── Criminalité / arrestations / vols ──────────────────────────────────────────
def test_arrest_risk_higher_when_gauge_is_lower(db):
    setp(db, "arrest_risk_at_0", 80)
    setp(db, "arrest_risk_at_100", 10)
    setp(db, "crim_start", 50)
    with s.transaction(db):
        s._crim_change(db, G, A, -50, 0)       # jauge 0
        s._crim_change(db, G, B, +50, 0)       # jauge 100
    assert s.arrest_probability(db, G, A) == pytest.approx(80)
    assert s.arrest_probability(db, G, B) == pytest.approx(10)
    assert s.arrest_probability(db, G, A) > s.arrest_probability(db, G, B)


def test_arrest_disabled_until_configured(db):
    assert s.arrest_probability(db, G, A) == 0.0


def test_theft_unconfigured_is_refused_without_side_effects(db):
    give(db, B, argent=100)
    with pytest.raises(params.NotConfigured):
        s.theft(db, G, A, B, "rob")
    assert s.balances(db, G, B)["argent"] == 100


class Always(random.Random):
    def __init__(self, v):
        super().__init__(0)
        self.v = v

    def random(self):
        return self.v


def cfg_theft(db, mode="rob", success=100, pct=10, cap=None, arrest=100):
    setp(db, f"{mode}_success", success)
    setp(db, f"{mode}_pct", pct)
    setp(db, f"{mode}_arrest", arrest)
    if cap is not None:
        setp(db, f"{mode}_cap", cap)


def test_rob_success_moves_money_and_notifies_victim_only_on_success(db):
    give(db, B, argent=1000)
    cfg_theft(db, "rob", pct=10, cap=60)
    r = s.theft(db, G, A, B, "rob", Always(0.0), now=100)
    assert r == {"outcome": "success", "amount": 60}                  # plafonné
    assert (s.balances(db, G, A)["argent"], s.balances(db, G, B)["argent"]) == (60, 940)
    assert db.execute("SELECT COUNT(*) FROM eco_outbox WHERE kind='theft_victim'").fetchone()[0] == 1
    cfg_theft(db, "rob", success=0, arrest=0)
    s.theft(db, G, A, B, "rob", Always(0.99), now=200)
    assert db.execute("SELECT COUNT(*) FROM eco_outbox WHERE kind='theft_victim'").fetchone()[0] == 1


def test_theft_guards_self_and_technical_spam(db):
    give(db, B, argent=100)
    cfg_theft(db, "rob")
    with pytest.raises(s.InvalidTarget):
        s.theft(db, G, A, A, "rob")
    s.theft(db, G, A, B, "rob", Always(0.0), now=100)
    with pytest.raises(s.OnCooldown):
        s.theft(db, G, A, B, "rob", Always(0.0), now=101)            # double exécution rapprochée
    s.theft(db, G, A, B, "rob", Always(0.0), now=110)                # aucune limite quotidienne


def test_braquage_blocked_by_banker_protection_and_never_goes_negative(db):
    give(db, A, frost=2000)
    s.buy_job(db, G, A, "banquier", now=0)
    s.balances(db, G, B)                                              # crée la ligne du joueur
    with s.transaction(db):
        db.execute("UPDATE users SET bank=1000 WHERE user_id=?", (B,))
    cfg_theft(db, "braquage", pct=50)
    s.bank_protect(db, G, A, B, now=10)
    with pytest.raises(s.NotAvailable):
        s.theft(db, G, C, B, "braquage", Always(0.0), now=20)
    r = s.theft(db, G, C, B, "braquage", Always(0.0), now=10 + catalog.BANK_PROTECTION_SECONDS + 1)
    assert r["amount"] == 500 and db.execute("SELECT bank FROM users WHERE user_id=?", (B,)).fetchone()[0] == 500
    with pytest.raises(s.EconomyError):
        s.bank_protect(db, G, A, B, now=10 + 100)                    # (cooldown 5 h du Banquier)


def test_failed_theft_with_arrest_jails_for_two_hours(db):
    give(db, B, argent=100)
    cfg_theft(db, "rob", success=0, arrest=100)
    setp(db, "arrest_risk_at_0", 100)
    setp(db, "arrest_risk_at_100", 100)
    setp(db, "crim_start", 50)
    r = s.theft(db, G, A, B, "rob", Always(0.5), now=1000)
    assert r["outcome"] == "arrested"
    assert s.jail_release_at(db, G, A, now=1001) == 1000 + catalog.PRISON_SECONDS


def test_hack_requires_hacker_job(db):
    cfg_theft(db, "hack")
    with pytest.raises(s.WrongJob):
        s.theft(db, G, A, B, "hack")


def test_garde_captures_recent_illegal_action(db):
    give(db, C, frost=1200)
    s.buy_job(db, G, C, "garde", now=0)
    for k, v in {"garde_window_s": 600, "garde_success": 100, "garde_reward": 77}.items():
        setp(db, k, v)
    cfg_theft(db, "rob")
    give(db, B, argent=100)
    s.theft(db, G, A, B, "rob", Always(0.0), now=1000)               # A commet un acte illégal
    r = s.garde_capture(db, G, C, Always(0.0), now=1100)
    assert r["outcome"] == "captured" and r["target"] == A
    assert s.jail_release_at(db, G, A, now=1101) == 1100 + catalog.PRISON_SECONDS
    assert s.balances(db, G, C)["argent"] == 77
    with pytest.raises(s.OnCooldown):
        s.garde_capture(db, G, C, Always(0.0), now=1200)


def test_contract_deadline_and_reward(db):
    give(db, A, frost=4600)
    s.buy_job(db, G, A, "assassin", now=0)
    setp(db, "contrat_deadline_h", 2)
    setp(db, "contrat_reward", 900)
    c = s.contract_create(db, G, A, [A, B, C], random.Random(1), now=100)
    assert c["target"] in (B, C)
    assert s.contract_validate(db, G, A, now=200) == {"status": "done", "reward": 900, "target": c["target"]}
    with pytest.raises(s.NotAvailable):
        s.contract_validate(db, G, A, now=201)
    c2 = s.contract_create(db, G, A, [B], random.Random(1), now=100 + 5 * 3600)
    assert s.contract_validate(db, G, A, now=c2["deadline"] + 1)["status"] == "expired"


def test_trafic_outcomes(db):
    give(db, A, frost=2500)
    s.buy_job(db, G, A, "trafiquant", now=0)
    for k, v in {"trafic_min": 100, "trafic_max": 100, "trafic_success": 50, "trafic_loss": 30}.items():
        setp(db, k, v)
    r = s.run_activity(db, G, A, "trafic", Always(0.0), now=10)
    assert r == {"outcome": "success", "delta": 100}
    give(db, A, argent=0)
    with pytest.raises(s.OnCooldown):
        s.run_activity(db, G, A, "trafic", Always(0.0), now=11)
    r = s.run_activity(db, G, A, "trafic", Always(0.99), now=10 + catalog.SPECIAL_COOLDOWN_SECONDS)
    assert r == {"outcome": "fail", "delta": -30}


def test_pute_three_events_probabilities_must_sum_100(db):
    for k, v in {"pute_p_satisfied": 50, "pute_p_unhappy": 30, "pute_p_police": 10, "pute_gain": 40,
                 "pute_penalty": 20}.items():
        setp(db, k, v)
    with pytest.raises(params.NotConfigured):
        s.run_pute(db, G, A)
    setp(db, "pute_p_police", 20)
    r = s.run_pute(db, G, A, Always(0.0), now=100)
    assert r["text"] == "Le client est satisfait" and r["delta"] == 40
    r = s.run_pute(db, G, A, Always(0.6), now=100 + catalog.SPECIAL_COOLDOWN_SECONDS)
    assert r["text"] == "Le client n'a pas aimé"
    assert s.balances(db, G, A)["argent"] == 20                       # pénalité plafonnée au solde
    r = s.run_pute(db, G, A, Always(0.95), now=100 + 2 * catalog.SPECIAL_COOLDOWN_SECONDS)
    assert r["text"] == "La police a débarqué"


# ── Prestige ──────────────────────────────────────────────────────────────────
def test_prestige_decay_and_dog_slows_it(db):
    setp(db, "prestige_start", 100)
    setp(db, "prestige_decay_per_hour", 10)
    setp(db, "prestige_dog_factor", 0.5)
    s.prestige_apply(db, G, A, 0, now=0)
    s.prestige_apply(db, G, B, 0, now=0)
    s.add_item(db, G, B, catalog.DOG_KEY)
    assert s.prestige_get(db, G, A, now=3600 * 4) == pytest.approx(60)
    assert s.prestige_get(db, G, B, now=3600 * 4) == pytest.approx(80)  # ralentit, n'augmente pas
    assert s.prestige_get(db, G, A, now=3600 * 99) == 0                # plancher 0
    assert s.prestige_apply(db, G, B, +1000, now=0) == 100             # plafond 100


# ── Popularité ─────────────────────────────────────────────────────────────────
def test_popularity_up_down_popup(db):
    s.pop_give(db, G, A, B, +1, now=0)
    s.pop_give(db, G, C, B, +1, now=0)
    assert s.popularity(db, G, B) == 2
    s.pop_give(db, G, A, B, -1, now=100)
    assert s.popularity(db, G, B) == 1
    with pytest.raises(s.OnCooldown):
        s.pop_give(db, G, A, B, -1, now=101)
    with pytest.raises(s.InvalidTarget):
        s.pop_give(db, G, A, A, +1)
    g = s.popup(db, G, A, random.Random(2), now=0)
    assert 1 <= g["gain"] <= 12
    with pytest.raises(s.OnCooldown):
        s.popup(db, G, A, now=43199)
    s.popup(db, G, A, now=43200)
    assert [r["user_id"] for r in s.top_popularity(db, G)][0] in (A, B)


def test_popularity_never_negative(db):
    s.pop_give(db, G, A, B, -1, now=0)
    assert s.popularity(db, G, B) == 0


# ── Quêtes ────────────────────────────────────────────────────────────────────
def test_quests_three_daily_progress_and_single_reward(db):
    for i in range(5):
        s.quest_template_add(db, G, "daily", "claim", f"Quête {i}", 1, "argent", 10)
    qs = s.quests_for(db, G, A, "daily", random.Random(1), now=0)
    assert len(qs) == 3
    again = s.quests_for(db, G, A, "daily", random.Random(9), now=100)
    assert [q["id"] for q in again] == [q["id"] for q in qs]
    s.quest_progress(db, G, A, "claim", 1, now=10)
    s.quest_progress(db, G, A, "claim", 1, now=11)
    done = [q for q in s.quests_for(db, G, A, "daily", now=12) if q["status"] == "done"]
    assert len(done) == 3 and s.balances(db, G, A)["argent"] == 30      # récompense versée une fois
    assert len(s.quests_for(db, G, A, "daily", random.Random(3), now=86400 + 1)) == 3  # renouvellement 24 h


def test_weekly_assigns_four(db):
    for i in range(6):
        s.quest_template_add(db, G, "weekly", "mine", f"Hebdo {i}", 5, "frost", 1)
    assert len(s.quests_for(db, G, A, "weekly", random.Random(1), now=0)) == 4


# ── Paramètres ────────────────────────────────────────────────────────────────
def test_params_validation_and_missing_report(db):
    assert "rob_pct" in params.missing(db, G)
    assert params.parse_value("rob_pct", "12,5%") == 12.5
    with pytest.raises(params.ParamError):
        params.parse_value("rob_pct", "120")
    with pytest.raises(params.ParamError):
        params.parse_value("inconnu", "1")
    setp(db, "rob_pct", 5)
    assert "rob_pct" not in params.missing(db, G)
    assert params.get(db, G + 1, "rob_pct") is None                    # isolation par serveur


def test_guild_isolation_of_balances(db):
    s.adjust(db, 1, A, "argent", 10, "t")
    s.adjust(db, 2, A, "argent", 99, "t")
    assert s.balances(db, 1, A)["argent"] == 10 and s.balances(db, 2, A)["argent"] == 99


def test_negative_balances_impossible_via_adjust(db):
    with pytest.raises(s.InsufficientFunds):
        s.adjust(db, G, A, "frost", -1, "t")


# ── Migration / redémarrage ───────────────────────────────────────────────────
def test_migration_idempotent_and_preserves_legacy_balances(path):
    d = connect(path)
    s.adjust(d, G, A, "argent", 123, "t")
    assert schema.init_db(d, path) == schema.SCHEMA_VERSION
    assert schema.init_db(d, path) == schema.SCHEMA_VERSION
    assert s.balances(d, G, A)["argent"] == 123
    assert d.execute("SELECT COUNT(*) FROM eco_jobs").fetchone()[0] == 9
    assert d.execute("SELECT COUNT(*) FROM eco_items WHERE source='winnestore'").fetchone()[0] == 21
    assert d.execute("SELECT COUNT(*) FROM eco_items WHERE item_key='tesla_cybernetique' AND source='special'").fetchone()[0] == 1


def test_outbox_resumes_after_restart(path):
    d1 = connect(path)
    s.adjust(d1, G, A, "argent", 5, "t")
    with s.transaction(d1):
        d1.execute("INSERT INTO eco_outbox (guild_id,user_id,kind,payload,created_at) VALUES (1,1,'card_dm','{}',0)")
    d1.close()
    d2 = connect(path)
    rows = s.outbox_pending(d2)
    assert len(rows) == 1
    s.outbox_mark(d2, rows[0]["id"], True)
    assert s.outbox_pending(d2) == []
