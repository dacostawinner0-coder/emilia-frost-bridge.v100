"""Test de fumée : exécute les vraies commandes v2 avec un contexte Discord simulé."""
from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("discord")

import emilia_extra as extra            # noqa: E402
import emilia_frost as ef               # noqa: E402
import emilia_help_patch                # noqa: E402
import economy_v2                       # noqa: E402
from economy_v2 import schema, service as s, params   # noqa: E402

G = 4242


@pytest.fixture(scope="module", autouse=True)
def installed():
    if extra.bot.get_command("conversion") is None:
        emilia_help_patch.apply(extra)
        economy_v2.install(extra.bot)


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = str(tmp_path / "cmd.db")

    def connect():
        db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        return db
    monkeypatch.setattr(ef, "connect", connect)
    monkeypatch.setattr(ef, "OWNER_ID", 777)
    db = connect()
    ef.init_db(db)
    ef.init_db_complements(db)
    schema.init_db(db, path)
    db.close()
    return connect


def member(uid, name="Joueur", bot=False):
    m = MagicMock()
    m.id, m.display_name, m.bot = uid, name, bot
    m.mention = f"<@{uid}>"
    m.display_avatar.url = "https://example.invalid/a.png"
    m.guild = SimpleNamespace(id=G)
    return m


def make_ctx(uid=1, prefix="!"):
    ctx = MagicMock()
    ctx.guild = MagicMock()
    ctx.guild.id = G
    ctx.guild.members = [member(i) for i in range(1, 6)]
    ctx.author = member(uid)
    ctx.author.guild = ctx.guild
    ctx.author.guild_permissions.administrator = False        # simple membre
    ctx.author.guild_permissions.moderate_members = False
    ctx.author.roles = []
    ctx.guild.owner_id = -1
    ctx.prefix = prefix
    ctx.message.id = 9000 + uid
    ctx.send = AsyncMock()
    return ctx


def call(name, ctx, *a, **kw):
    cmd = extra.bot.get_command(name)
    return asyncio.run(cmd.callback(ctx, *a, **kw))


def sent_text(ctx):
    parts = []
    for c in ctx.send.call_args_list:
        if c.args:
            parts.append(str(c.args[0]))
        if c.kwargs.get("content"):
            parts.append(str(c.kwargs["content"]))
        e = c.kwargs.get("embed")
        if e is not None:
            parts.append((e.title or "") + " " + (e.description or "")
                         + " ".join(f"{f.name} {f.value}" for f in e.fields))
    return "\n".join(parts)


def test_solde_shows_three_currencies(env):
    ctx = make_ctx()
    call("solde", ctx)
    text = sent_text(ctx)
    for word in ("Argent", "Frost", "Flocons", "Métier", "Prestige", "Criminalité"):
        assert word in text


def test_conversion_panel_opens(env):
    ctx = make_ctx()
    call("conversion", ctx)
    kwargs = ctx.send.call_args.kwargs
    assert "650 Argent = 1 Frost" in kwargs["embed"].description and kwargs["view"] is not None


def test_buyjob_lists_jobs_without_xmas_job_when_disabled(env):
    db = env()
    params.set_(db, G, "xmas_enabled", False)
    db.close()
    ctx = make_ctx()
    call("buyjob", ctx)
    text = sent_text(ctx)
    assert "Mineur" in text and "provisoire" in text and "Petit Papa Noël" not in text


def test_mine_claim_and_unconfigured_messages(env):
    ctx = make_ctx()
    call("mine", ctx)
    assert "Gain" in sent_text(ctx)
    ctx2 = make_ctx()
    call("mine", ctx2)
    assert "Disponible" in sent_text(ctx2)                      # cooldown persisté
    ctx3 = make_ctx()
    call("claim", ctx3)
    assert "aucun métier" in sent_text(ctx3).lower()
    db = env()
    s.adjust(db, G, 1, "frost", 500, "t")
    s.buy_job(db, G, 1, "mineur")
    db.close()
    ctx4 = make_ctx()
    call("claim", ctx4)
    assert "paramètre" in sent_text(ctx4) and "claim:mineur" in sent_text(ctx4)   # fréquence « À définir »


def test_claim_plus_prefix_routes_to_ticket_command(env, monkeypatch):
    seen = {}
    legacy = extra.bot.get_command("close")      # ne pas toucher : on vérifie seulement le dispatch
    assert legacy is not None
    ctx = make_ctx(prefix="+")
    ctx.channel = MagicMock()
    # le claim ticket legacy exige mod_check ; sans droits il répond « pas pour toi » => prouve l'aiguillage
    monkeypatch.setattr(ef, "mod_check", lambda c: False)
    import emilia_extra
    monkeypatch.setattr(emilia_extra, "mod_check", lambda c: False, raising=False)
    call("claim", ctx)
    assert ctx.send.await_count == 1
    assert "paramètre" not in sent_text(ctx) and "métier" not in sent_text(ctx).lower()


def test_thefts_refuse_bots_and_self_and_unconfigured(env):
    ctx = make_ctx()
    call("rob", ctx, member(2, bot=True))
    assert "bots" in sent_text(ctx)
    ctx = make_ctx()
    call("rob", ctx, ctx.author)
    assert "toi-même" in sent_text(ctx)
    ctx = make_ctx()
    call("rob", ctx, member(2))
    assert "n'est pas encore configuré" in sent_text(ctx)


def test_winnestore_without_prices_explains(env):
    ctx = make_ctx()
    call("winnestore", ctx)
    assert "winneprice" in sent_text(ctx)


def test_noel_list_and_owner_commands_protected(env):
    ctx = make_ctx()
    call("noel", ctx)
    text = sent_text(ctx)
    assert "Chien Noël" in text and "12" in text and "provisoire" in text
    ctx = make_ctx(uid=5)
    call("ecoset", ctx, "rob_pct", value="5")
    assert ef.q("no_perm") in sent_text(ctx) or "pas pour toi" in sent_text(ctx) or ctx.send.await_count == 1
    db = env()
    assert params.get(db, G, "rob_pct") is None                  # non propriétaire : rien modifié
    db.close()
    ctx = make_ctx(uid=777)
    call("ecoset", ctx, "rob_pct", value="5")
    db = env()
    assert params.get(db, G, "rob_pct") == 5.0
    call("ecoset", ctx, "rob_pct", value="500")                  # validation
    assert params.get(db, G, "rob_pct") == 5.0
    db.close()


def test_ecoparams_report_is_a_file_listing_missing(env):
    ctx = make_ctx(uid=777)
    call("ecoparams", ctx)
    f = ctx.send.call_args.kwargs["file"]
    text = f.fp.read().decode("utf-8")
    assert "À DÉFINIR" in text and "gacha_table" in text and "WINNESTORE sans prix Frost" in text


def test_trade_flow_and_market_staff_guard(env):
    db = env()
    s.adjust(db, G, 1, "frost", 700, "t")
    s.buy_job(db, G, 1, "marchand")
    s.add_item(db, G, 1, "toyota_corolla")
    s.adjust(db, G, 2, "argent", 1000, "t")
    db.close()
    trade = extra.bot.get_command("trade")
    ctx = make_ctx(1)
    asyncio.run(trade.get_command("sell").callback(ctx, 300, item="Toyota Corolla"))
    assert "#1" in sent_text(ctx) or "publiée" in sent_text(ctx)
    ctx = make_ctx(2)
    asyncio.run(trade.get_command("buy").callback(ctx, 1))
    assert "Achat effectué" in sent_text(ctx)
    ctx = make_ctx(3)
    call("marketadd", ctx, spec="Rôle | 10 | argent | role | 1 | - | test")
    db = env()
    assert db.execute("SELECT COUNT(*) FROM eco_server_items").fetchone()[0] == 0    # pas admin : refusé
    db.close()


def test_daily_weekly_without_templates_and_with(env):
    ctx = make_ctx()
    call("daily", ctx)
    assert "questadd" in sent_text(ctx)
    db = env()
    for i in range(3):
        s.quest_template_add(db, G, "daily", "mine", f"Miner {i}", 1, "argent", 10)
    db.close()
    ctx = make_ctx()
    call("daily", ctx)
    assert sent_text(ctx).count("Miner") == 3


@pytest.mark.parametrize("name", ["pileouface", "des", "pfc", "nombre", "quiz", "blackjack", "slots"])
def test_minigames_run_against_bot_and_pay_fixed_reward(env, monkeypatch, name):
    from economy_v2 import cogs2
    monkeypatch.setattr(cogs2, "LOBBY_SECONDS", 0)
    monkeypatch.setattr(cogs2.asyncio, "sleep", AsyncMock())
    db = env()
    params.set_(db, G, "game_reward", {"type": "argent", "amount": 10})
    db.close()
    ctx = make_ctx(1)
    sent = []
    msg = MagicMock()
    msg.edit = AsyncMock()
    async def send(*a, **k):
        sent.append(k)
        return msg
    ctx.send = send
    cmd = extra.bot.get_command(name)
    async def go():
        async def wait_for(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError
        monkeypatch.setattr(cogs2.asyncio, "wait_for", wait_for)
        await cmd.callback(ctx)
    asyncio.run(go())
    assert any("résultat" in str(k.get("embed").title) for k in sent if k.get("embed")), sent
    db = env()
    assert db.execute("SELECT COUNT(*) FROM eco_game_history").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM eco_game_lock").fetchone()[0] == 0
