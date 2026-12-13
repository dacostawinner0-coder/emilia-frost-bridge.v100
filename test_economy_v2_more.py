"""Familles, Ballon d'Or, mini-jeux sans mise, journal, activité (sqlite3 pur, sans Discord)."""
from __future__ import annotations

import json
import random
import sqlite3

import pytest

from economy_v2 import ballon, families as fam, games, params, schema, service as s

G = 1
A, B, C, D, E = 10, 20, 30, 40, 50
LEGACY = [
    """CREATE TABLE users (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        wallet INTEGER NOT NULL DEFAULT 0 CHECK (wallet >= 0), bank INTEGER NOT NULL DEFAULT 0 CHECK (bank >= 0),
        xp INTEGER NOT NULL DEFAULT 0, level INTEGER NOT NULL DEFAULT 1, job TEXT,
        family_id INTEGER, family_role TEXT, PRIMARY KEY (guild_id, user_id))""",
    """CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL, action TEXT NOT NULL, amount INTEGER NOT NULL, created_at INTEGER NOT NULL)""",
    """CREATE TABLE prison (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL, reason TEXT, by_id INTEGER, started_at INTEGER NOT NULL,
        released_at INTEGER NOT NULL, released INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE families (guild_id INTEGER NOT NULL, id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
        tag TEXT NOT NULL, leader_id INTEGER NOT NULL, coleader_id INTEGER, treasury INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL)""",
]


def connect(path):
    db = sqlite3.connect(path, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    return db


@pytest.fixture
def path(tmp_path):
    p = str(tmp_path / "m.db")
    d = connect(p)
    for st in LEGACY:
        d.execute(st)
    d.commit()
    d.close()
    return p


@pytest.fixture
def db(path):
    d = connect(path)
    schema.init_db(d, path)
    yield d
    d.close()


def give(db, u, cur="argent", n=10_000):
    s.adjust(db, G, u, cur, n, "test")


# ═══════════ Familles ═══════════
def test_family_create_cost_and_rules(db):
    give(db, A, n=5000)
    fid = fam.create(db, G, A, "Les Givrés", now=100)
    assert s.balances(db, G, A)["argent"] == 500                 # 4 500 débités
    assert fam.membership(db, G, A)["grade"] == "chef"
    with pytest.raises(s.EconomyError):
        fam.create(db, G, A, "Autre", now=101)                   # déjà dans une famille
    give(db, B, n=5000)
    with pytest.raises(s.EconomyError):
        fam.create(db, G, B, "  les   givrés ")                  # nom unique (insensible casse/espaces)
    assert fam.family(db, G, fid)["balance"] == 0
    give(db, C, n=100)
    with pytest.raises(s.InsufficientFunds):
        fam.create(db, G, C, "Pauvres")
    assert s.balances(db, G, C)["argent"] == 100                 # rien débité


def test_family_roles_deposit_withdraw_and_invites(db):
    give(db, A, n=5000)
    give(db, B, n=1000)
    give(db, C, n=1000)
    fam.create(db, G, A, "Givre", now=0)
    with pytest.raises(s.EconomyError):
        fam.accept_invite(db, G, B, now=1)                       # pas d'invitation
    fam.invite(db, G, A, B, now=1)
    assert fam.accept_invite(db, G, B, now=2) == "Givre"
    fam.invite(db, G, A, C, now=1)
    with pytest.raises(s.NotAvailable):
        fam.accept_invite(db, G, C, now=1 + fam.INVITE_TTL + 1)  # invitation expirée
    with pytest.raises(s.EconomyError):
        fam.invite(db, G, B, C)                                  # seul le chef invite
    assert fam.deposit(db, G, B, 400) == 400
    with pytest.raises(s.EconomyError):
        fam.withdraw(db, G, B, 100)                              # un simple membre dépose seulement
    fam.set_grade(db, G, A, B, "majeur")
    assert fam.withdraw(db, G, B, 150) == 250                    # le majeur peut retirer
    with pytest.raises(s.InsufficientFunds):
        fam.withdraw(db, G, A, 10_000)                           # jamais au-delà de la caisse
    assert s.balances(db, G, B)["argent"] == 750


def test_family_dues_make_negative_debt_not_member_debit(db):
    give(db, A, n=5000)
    give(db, B, n=3000)
    fam.create(db, G, A, "Dette", now=0)
    fid = fam.membership(db, G, A)["family_id"]
    params.set_(db, G, "family_dues_interval_s", 1000)
    fam.start_dues(db, G, now=0)
    fam.invite(db, G, A, B, now=1)
    fam.accept_invite(db, G, B, now=2)
    assert fam.charge_dues(db, now=999) == 0
    assert fam.charge_dues(db, now=1000) == 1
    assert fam.family(db, G, fid)["balance"] == -126             # dette négative
    assert fam.charge_dues(db, now=1000) == 0                    # idempotent : pas de double prélèvement
    assert s.balances(db, G, B)["argent"] == 3000                # membres jamais débités automatiquement
    assert fam.charge_dues(db, now=3500) == 1                    # échéances 2000 et 3000 manquées : rattrapées (2 périodes)
    assert fam.family(db, G, fid)["balance"] == -126 * 3
    with pytest.raises(s.InsufficientFunds):
        fam.withdraw(db, G, A, 1)                                # pas de retrait dans une dette
    fam.deposit(db, G, B, 1000)                                  # un dépôt rembourse d'abord la dette
    assert fam.family(db, G, fid)["balance"] == 1000 - 126 * 3


def test_family_no_dues_when_interval_not_configured(db):
    give(db, A, n=5000)
    fam.create(db, G, A, "Calme", now=0)
    assert fam.charge_dues(db, now=10**9) == 0


def test_family_max_members_configurable(db):
    for u in (A, B, C):
        give(db, u, n=5000)
    fam.create(db, G, A, "Petite", now=0)
    params.set_(db, G, "family_max_members", 2)
    fam.invite(db, G, A, B)
    fam.accept_invite(db, G, B)
    with pytest.raises(s.EconomyError):
        fam.invite(db, G, A, C)


def test_family_leave_kick_leadership_and_dissolution(db):
    give(db, A, n=5000)
    give(db, B, n=100)
    fam.create(db, G, A, "Quitte", now=0)
    fam.invite(db, G, A, B)
    fam.accept_invite(db, G, B)
    fam.deposit(db, G, B, 100)
    with pytest.raises(s.EconomyError):
        fam.leave(db, G, A)                                      # le chef ne part pas s'il reste du monde
    fam.transfer_leadership(db, G, A, B)
    assert fam.membership(db, G, B)["grade"] == "chef" and fam.membership(db, G, A)["grade"] == "majeur"
    with pytest.raises(s.EconomyError):
        fam.kick(db, G, A, B)                                    # plus chef
    fam.kick(db, G, B, A)
    assert fam.membership(db, G, A) is None
    assert "dissoute" in fam.leave(db, G, B)
    assert s.balances(db, G, B)["argent"] == 100                 # caisse positive rendue à la dissolution


def test_family_ranking_and_best_family_requires_config(db):
    for u in (A, B):
        give(db, u, n=6000)
    fam.create(db, G, A, "Alpha", now=0)
    fam.create(db, G, B, "Beta", now=0)
    fam.deposit(db, G, B, 1000)
    assert [r["name"] for r in fam.ranking(db, G)] == ["Beta", "Alpha"]
    with pytest.raises(params.NotConfigured):
        fam.best_family(db, G)
    params.set_(db, G, "best_family_metric", "balance")
    assert fam.best_family(db, G)["name"] == "Beta"


def test_family_blocked_when_jailed(db):
    give(db, A, n=5000)
    s.jail(db, G, A, now=0)
    with pytest.raises(s.Jailed):
        fam.create(db, G, A, "Prison", now=10)


def test_import_legacy_families_once_and_keeps_legacy_tables(db):
    db.execute("INSERT INTO families (guild_id,name,tag,leader_id,treasury,created_at) VALUES (1,'Vieux','V',10,700,5)")
    db.execute("INSERT INTO users (guild_id,user_id,family_id,family_role) VALUES (1,10,1,'chef'),(1,20,1,'membre'),(1,30,1,'co-chef')")
    db.commit()
    assert fam.import_legacy(db) == 1
    assert fam.import_legacy(db) == 0                            # une seule fois
    grades = {r["user_id"]: r["grade"] for r in db.execute("SELECT * FROM eco_family_members")}
    assert grades == {10: "chef", 20: "membre", 30: "majeur"}
    assert fam.family_of(db, G, 20)["balance"] == 700
    assert db.execute("SELECT COUNT(*) FROM families").fetchone()[0] == 1   # legacy intact


# ═══════════ Ballon d'Or ═══════════
DAY = 86400
T_DEC = 1_764_547_200          # 2025-12-01 00:00 UTC
T_JAN = ballon.next_month_start(T_DEC)


def seed_players(db, n=9):
    ids = list(range(100, 100 + n))
    for i, u in enumerate(ids):
        with s.transaction(db):
            db.execute("INSERT OR IGNORE INTO users (guild_id,user_id,wallet,level,xp) VALUES (?,?,?,?,?)", (G, u, 1000 - i * 10, 2 + n - i, 5))
            db.execute("INSERT OR REPLACE INTO eco_popularity (guild_id,user_id,points) VALUES (?,?,?)", (G, u, 100 - i))
    return ids


def test_top8_round_robin_counts_each_member_once():
    ranks = {"popularity": [1, 2, 3], "argent": [1, 4, 5], "messages": [2, 6], "voice": [7], "level": [1, 8, 9, 10]}
    top = ballon.select_top8(ranks)
    assert top == [1, 4, 2, 7, 8, 3, 5, 6]


def test_event_timeline_announce_vote_results(db):
    ids = seed_players(db)
    ballon.configure(db, G, 555, finalist_role_id=777)
    assert ballon.ensure_event(db, G, now=T_JAN - 6 * DAY) is None            # trop tôt (avant J-5)
    acts = ballon.advance(db, G, now=T_JAN - 5 * DAY)
    assert [a[0] for a in acts] == ["announce"]
    eid = acts[0][1]
    assert len(ballon.candidates(db, eid)) == 8
    assert ballon.advance(db, G, now=T_JAN - 4 * DAY) == []                   # idempotent
    with pytest.raises(s.NotAvailable):
        ballon.vote(db, G, eid, 999, ballon.candidates(db, eid)[:2], now=T_JAN - DAY)   # vote pas encore ouvert
    assert [a[0] for a in ballon.advance(db, G, now=T_JAN)] == ["vote_open"]
    cands = ballon.candidates(db, eid)
    for i, voter in enumerate([900, 901, 902, 903]):
        ballon.vote(db, G, eid, voter, cands[: 5], now=T_JAN + 10 + i)
    ballon.vote(db, G, eid, 904, cands[3:8], now=T_JAN + 20)
    with pytest.raises(s.InvalidTarget):
        ballon.vote(db, G, eid, cands[0], [cands[0]], now=T_JAN + 30)         # pas d'auto-vote
    with pytest.raises(s.EconomyError):
        ballon.vote(db, G, eid, 905, cands[:6], now=T_JAN + 30)               # 5 maximum
    ballon.vote(db, G, eid, 900, cands[:3], now=T_JAN + 40)                   # revoter remplace
    assert sum(ballon.tally(db, eid).values()) == 3 + 5 * 3 + 5
    acts = ballon.advance(db, G, now=T_JAN + DAY)
    assert [a[0] for a in acts] == ["vote_closed"]
    fin = ballon.finalists(db, eid)
    assert len(fin) == 5
    assert ballon.roles_for_member(db, G, fin[0]) == [777]                    # rôle à restaurer au retour
    assert ballon.roles_for_member(db, G, 12345) == []
    with pytest.raises(s.NotAvailable):
        ballon.vote(db, G, eid, 910, cands[:2], now=T_JAN + DAY + 1)          # vote clos
    assert ballon.advance(db, G, now=T_JAN + DAY + 3 * DAY - 1) == []
    assert [a[0] for a in ballon.advance(db, G, now=T_JAN + DAY + 3 * DAY)] == ["results"]
    assert ballon.advance(db, G, now=T_JAN + 10 * DAY) == []


def test_vote_requires_ballon_configuration_and_enough_players(db):
    assert ballon.ensure_event(db, G, now=T_JAN - DAY) is None                # non configuré
    ballon.configure(db, G, 1)
    assert ballon.ensure_event(db, G, now=T_JAN - DAY) is None                # pas assez de membres actifs


def test_persistent_tie_needs_owner_decision(db):
    seed_players(db)
    ballon.configure(db, G, 555)
    eid = ballon.advance(db, G, now=T_JAN - 5 * DAY)[0][1]
    ballon.advance(db, G, now=T_JAN)
    cands = ballon.candidates(db, eid)
    # aucun vote : tous à égalité de voix -> départage par les 5 statistiques ; on force une égalité totale
    with s.transaction(db):
        db.execute("UPDATE eco_ballon_candidates SET stats='{}' WHERE event_id=?", (eid,))
    ranks_equal = lambda *_a, **_k: {k: [] for k in ballon.RANKINGS}
    orig = ballon.rankings
    ballon.rankings = ranks_equal
    try:
        res = ballon.close_vote(db, eid, now=T_JAN + DAY)
    finally:
        ballon.rankings = orig
    assert res["stage"] == "needs_decision" and len(res["tied"]) == 8
    assert ballon.owner_summary(db, eid)["difficulties"]
    with pytest.raises(s.EconomyError):
        ballon.resolve(db, eid, cands[:4])                                    # exactement 5
    ballon.resolve(db, eid, cands[:5])
    assert ballon.finalists(db, eid) == sorted(cands[:5]) and ballon.event(db, eid)["stage"] == "closed"


def test_awards_single_individual_trophy_rule_and_finalist_derivation(db):
    seed_players(db)
    ballon.configure(db, G, 555)
    eid = ballon.advance(db, G, now=T_JAN - 5 * DAY)[0][1]
    ballon.advance(db, G, now=T_JAN)
    cands = ballon.candidates(db, eid)
    ballon.vote(db, G, eid, 900, cands[:5], now=T_JAN + 1)
    ballon.advance(db, G, now=T_JAN + DAY)
    fin = ballon.finalists(db, eid)
    ballon.award(db, eid, "Ballon d'Or", user_id=fin[0])
    with pytest.raises(s.EconomyError):
        ballon.award(db, eid, "Meilleur jeune", user_id=fin[0])               # un seul trophée individuel
    ballon.award(db, eid, "Top donateur", user_id=fin[0])                     # exception autorisée
    fid = 1
    ballon.award(db, eid, "Meilleure famille", family_id=fid)                 # exception autorisée
    with pytest.raises(s.EconomyError):
        ballon.award(db, eid, "Inconnue", user_id=fin[0])
    res = ballon.publish_results(db, eid, now=T_JAN + 5 * DAY)
    assert fin[0] not in res["finalist_distinction"] and len(res["finalist_distinction"]) == 4


def test_ballon_boxes_wait_for_configuration_then_deliver_once(db):
    seed_players(db)
    ballon.configure(db, G, 555)
    eid = ballon.advance(db, G, now=T_JAN - 5 * DAY)[0][1]
    ballon.advance(db, G, now=T_JAN)
    ballon.vote(db, G, eid, 900, ballon.candidates(db, eid)[:5], now=T_JAN + 1)
    ballon.advance(db, G, now=T_JAN + DAY)
    assert ballon.deliver_rewards(db, G) == []                                # box_table non configurée : rien d'inventé
    params.set_(db, G, "box_table", [{"type": "argent", "amount": 10, "weight": 100}])
    done = ballon.deliver_rewards(db, G, now=T_JAN + DAY + 1)
    assert len(done) == 5 and {d["kind"] for d in done} == {"finalist_box"}   # les 3 autres attendent la cérémonie
    assert ballon.deliver_rewards(db, G) == []                                # une seule fois
    ballon.advance(db, G, now=T_JAN + 4 * DAY)                                # résultats
    done = ballon.deliver_rewards(db, G, now=T_JAN + 4 * DAY)
    assert len(done) == 3 and {d["kind"] for d in done} == {"ceremony_box"}


def test_activity_tracking_feeds_rankings(db):
    ballon.track_activity(db, G, A, messages=5, now=T_DEC)
    ballon.track_activity(db, G, A, voice_minutes=7, now=T_DEC + 60)
    ballon.track_activity(db, G, B, messages=9, now=T_DEC)
    r = ballon.rankings(db, G, ballon.month_key(T_DEC))
    assert r["messages"] == [B, A] and r["voice"] == [A]
    assert ballon.rankings(db, G, "2030-01")["messages"] == []                # mois isolés


# ═══════════ Mini-jeux ═══════════
def test_game_logic_rps_dice_coin_guess_blackjack():
    assert games.rps({1: "pierre", 2: "ciseaux"}) == [1]
    assert games.rps({1: "pierre", 2: "pierre"}) == []                        # nul
    assert games.rps({1: "pierre", 2: "feuille", 3: "ciseaux"}) == []         # trois choix : nul
    assert sorted(games.rps({1: "pierre", 2: "ciseaux", 3: "ciseaux"})) == [1]
    rolls, win = games.dice([1, 2, 3], random.Random(4))
    assert all(2 <= r <= 12 for r in rolls.values()) and set(win) <= {1, 2, 3}
    res, winners = games.coin({1: "pile", 2: "face"}, random.Random(1))
    assert res in ("pile", "face") and len(winners) == 1
    assert games.guess({1: 10, 2: 60}, random.Random(0), secret=50)[1] == [2]
    assert sorted(games.guess({1: 40, 2: 60}, random.Random(0), secret=50)[1]) == [1, 2]
    assert games.hand_value([1, 13]) == 21 and games.hand_value([1, 1, 9]) == 21 and games.hand_value([10, 10, 5]) == 25
    assert games.blackjack_winners({1: [10, 9], 2: [10, 5, 10]}, [10, 8]) == [1]
    assert games.blackjack_winners({1: [10, 2]}, [10, 6, 10]) == [1]          # le croupier dépasse 21
    d = games.dealer_play([10, 2], [5, 9, 7])
    assert games.hand_value(d) >= 17
    reels, win = games.slots(random.Random(1))
    assert len(reels) == 3 and win == (len(set(reels)) == 1)
    q = games.quiz_question(random.Random(2))
    assert 0 <= q["answer"] < len(q["options"])


def test_game_reward_is_fixed_not_a_stake_and_needs_config(db):
    gid = games.start(db, G, [A, B], "pileouface")
    out = games.finish(db, G, gid, "pileouface", [A, B], [A])
    assert out["paid"] == [] and out["reward"] is None                        # sans `game_reward` : aucune récompense inventée
    params.set_(db, G, "game_reward", {"type": "argent", "amount": 25})
    gid = games.start(db, G, [A, B], "pileouface", now=1000)
    out = games.finish(db, G, gid, "pileouface", [A, B], [A], now=1000)
    assert out["paid"] == [A] and s.balances(db, G, A)["argent"] == 25 and s.balances(db, G, B)["argent"] == 0
    assert games.finish(db, G, gid, "pileouface", [A, B], [A], now=1000)["duplicate"]   # pas de double versement
    assert s.balances(db, G, A)["argent"] == 25


def test_game_bot_never_paid_and_cooldown_guard(db):
    params.set_(db, G, "game_reward", {"type": "frost", "amount": 1})
    gid = games.start(db, G, [A], "des", now=0)
    out = games.finish(db, G, gid, "des", [A, games.BOT], [games.BOT], now=0)
    assert out["paid"] == []
    for t, expect in ((100, [A]), (110, [])):                                 # 30 s de garde technique
        gid = games.start(db, G, [A], "des", now=t)
        assert games.finish(db, G, gid, "des", [A], [A], now=t)["paid"] == expect
    assert s.balances(db, G, A)["frost"] == 1


def test_game_double_participation_and_limits(db):
    games.start(db, G, [A, B], "quiz", now=0)
    with pytest.raises(s.EconomyError):
        games.start(db, G, [B, C], "quiz", now=1)                             # B déjà en partie
    games.start(db, G, [C], "quiz", now=1)                                    # autre joueur : ok
    with pytest.raises(s.EconomyError):
        games.start(db, G, [1, 2, 3, 4, 5], "quiz")                           # 4 participants maximum
    games.start(db, G, [B], "quiz", now=games.LOCK_TTL + 1)                   # verrou expiré
    gid = games.start(db, G, [D], "des", now=0)
    games.release(db, gid)
    games.start(db, G, [D], "des", now=1)


def test_game_win_counts_for_quests(db):
    params.set_(db, G, "game_reward", {"type": "argent", "amount": 5})
    s.quest_template_add(db, G, "daily", "game", "Gagner un jeu", 1, "argent", 50)
    s.quests_for(db, G, A, "daily", random.Random(0), now=0)
    gid = games.start(db, G, [A], "des", now=1)
    games.finish(db, G, gid, "des", [A], [A], now=1)
    assert s.balances(db, G, A)["argent"] == 55


# ═══════════ Journal privé ═══════════
def test_private_journal_entries_have_no_sensitive_data(db):
    give(db, A, "argent", 2000)
    s.convert(db, G, A, "argent_to_frost", 1300)
    s.adjust(db, G, B, "frost", 5, "admin_give", "par:1")
    rows = db.execute("SELECT payload FROM eco_outbox WHERE kind='journal'").fetchall()
    texts = [json.loads(r[0])["text"] for r in rows]
    assert any("Conversion" in t for t in texts) and any("administratif" in t for t in texts)
    assert all("token" not in t.lower() for t in texts)


def test_migration_v2_idempotent_on_v1_database(path):
    d = connect(path)
    schema.init_db(d, path)
    assert d.execute("SELECT MAX(version) FROM eco_schema").fetchone()[0] == 2
    assert schema.init_db(d, path) == 2
