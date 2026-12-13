"""Intégration : l'économie v2 s'installe sur le bot legacy réel sans conflit ni régression."""
from __future__ import annotations

import sqlite3

import pytest

pytest.importorskip("discord")

import emilia_extra as extra            # noqa: E402  (importe emilia_frost et enregistre ses commandes)
import emilia_frost as ef               # noqa: E402
import emilia_help_patch                # noqa: E402
import economy_v2                       # noqa: E402
from economy_v2 import schema, service as s   # noqa: E402

@pytest.fixture(scope="module")
def bot():
    if extra.bot.get_command("conversion") is None:       # une seule installation par processus de test
        emilia_help_patch.apply(extra)
        economy_v2.install(extra.bot)
    return extra.bot


def test_commands_registered_and_replaced(bot):
    for name in ("conversion", "buyjob", "claim", "mine", "trade", "trafic", "garde", "contrebande", "contrat",
                 "contratvalider", "banque", "hack", "braquage", "rob", "pute", "daily", "weekly", "topup", "up",
                 "down", "popup", "winnestore", "market", "noel", "gacha", "carte", "sac", "assuranceplus",
                 "setbox", "setopup", "marketadd", "ecoparams", "ecoset", "solde", "payer"):
        assert bot.get_command(name) is not None, name
    for name in ("daily", "mine", "solde", "payer", "claim"):
        assert bot.get_command(name).callback.__module__ == "economy_v2.cogs", name   # remplacé, pas empilé
    assert bot.get_command("market").callback.__module__ == "economy_v2.cogs"
    assert bot.get_command("marche") is not None and "market" not in bot.get_command("marche").aliases
    assert "trade" not in bot.get_command("echange").aliases
    assert {c.name for c in bot.get_command("trade").commands} == {"sell", "buy", "cancel"}


def test_other_modules_untouched(bot):
    for name in ("giveaway", "ticketpanel", "close", "warn", "ban", "setwelcome", "bump", "staffup", "famille"):
        assert bot.get_command(name) is not None, name


def test_prefix_routing(bot):
    for name in ("claim", "daily", "mine", "rob", "up", "conversion"):
        assert extra.kind_of(bot.get_command(name)) == "member", name
    for name in ("setbox", "setopup", "marketadd", "questadd"):
        assert extra.kind_of(bot.get_command(name)) == "staff", name
    for name in ("ecoset", "ecoparams", "jobprice", "winneprice"):
        assert extra.kind_of(bot.get_command(name)) == "owner", name
    assert "claim" not in ef.STAFF_COMMANDS and "claim" not in extra.STAFF_COMMANDS


def test_economy_commands_listed_in_help(bot):
    assert extra._category_of("conversion") == "💰 Économie"
    assert "💰 Économie" in emilia_help_patch.ACTIVE_CATEGORIES


def test_slash_daily_removed(bot):
    assert bot.tree.get_command("daily") is None


def test_migration_on_real_legacy_schema(tmp_path):
    path = str(tmp_path / "real.db")
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    ef.init_db(db)
    ef.init_db_complements(db)
    db.execute("INSERT INTO users (guild_id,user_id,wallet,bank) VALUES (1,2,500,40)")
    db.commit()
    assert schema.init_db(db, path) == schema.SCHEMA_VERSION
    assert schema.init_db(db, path) == schema.SCHEMA_VERSION            # idempotent
    b = s.balances(db, 1, 2)
    assert (b["argent"], b["bank"], b["frost"], b["flocons"]) == (500, 40, 0, 0)   # soldes legacy conservés
    s.adjust(db, 1, 2, "argent", 100, "t")
    assert db.execute("SELECT COUNT(*) FROM transactions WHERE user_id=2").fetchone()[0] == 1   # miroir legacy
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE users SET frost=-1 WHERE user_id=2")


def test_cogs2_replaces_legacy_and_registers_new_commands():
    import emilia_extra as extra
    bot = extra.bot
    for name in ("family", "setballon", "ballonaward", "ballonresolve", "ballonstatus", "famdues",
                 "pileouface", "des", "pfc", "nombre", "quiz", "blackjack", "slots"):
        assert bot.get_command(name) is not None, name
    for name in ("guerre", "ballonor", "ballonpayprice", "roulette", "courses"):
        assert bot.get_command(name) is None, name
    assert "famille" in bot.get_command("family").aliases
    assert {"create", "invite", "leave", "kick", "promote", "demote", "chef", "deposit", "withdraw", "top", "info"} <= {c.name for c in bot.get_command("family").commands}
    assert "setballon" in extra.STAFF_COMMANDS and "ballonaward" in extra.OWNER_COMMANDS
