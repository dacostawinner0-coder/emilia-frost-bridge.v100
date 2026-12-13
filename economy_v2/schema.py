"""Migrations SQLite versionnées de l'économie v2 (tables préfixées `eco_`).

Les tables legacy (`users`, `transactions`, `prison`, ...) ne sont jamais supprimées ni
réécrites : on ajoute seulement des colonnes (`users.frost`, `users.flocons`).
Une sauvegarde du fichier de base est faite avant toute migration en attente.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import time

from . import catalog

SCHEMA_VERSION = 2

_V1 = [
    # --- monnaies supplémentaires sur la table legacy -------------------------------
    ("ALTER users frost",
     "ALTER TABLE users ADD COLUMN frost INTEGER NOT NULL DEFAULT 0 CHECK (frost >= 0)"),
    ("ALTER users flocons",
     "ALTER TABLE users ADD COLUMN flocons INTEGER NOT NULL DEFAULT 0 CHECK (flocons >= 0)"),
    # --- idempotence + journal ------------------------------------------------------
    ("eco_ops", """CREATE TABLE IF NOT EXISTS eco_ops (
        op_id TEXT PRIMARY KEY, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        kind TEXT NOT NULL, created_at INTEGER NOT NULL)"""),
    ("eco_tx", """CREATE TABLE IF NOT EXISTS eco_tx (
        tx_id TEXT PRIMARY KEY, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        kind TEXT NOT NULL, currency TEXT NOT NULL, amount INTEGER NOT NULL,
        ref TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL)"""),
    ("idx eco_tx", "CREATE INDEX IF NOT EXISTS idx_eco_tx_user ON eco_tx (guild_id, user_id, created_at)"),
    # --- paramètres ---------------------------------------------------------------
    ("eco_params", """CREATE TABLE IF NOT EXISTS eco_params (
        guild_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT,
        PRIMARY KEY (guild_id, key))"""),
    # --- objets et inventaires ----------------------------------------------------
    ("eco_items", """CREATE TABLE IF NOT EXISTS eco_items (
        item_key TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL DEFAULT '',
        rarity TEXT NOT NULL DEFAULT '', source TEXT NOT NULL,
        price_frost INTEGER CHECK (price_frost IS NULL OR price_frost > 0),
        price_flocons INTEGER CHECK (price_flocons IS NULL OR price_flocons > 0),
        price_status TEXT NOT NULL DEFAULT 'non défini',
        cycle_stock INTEGER CHECK (cycle_stock IS NULL OR cycle_stock >= 0),
        active INTEGER NOT NULL DEFAULT 1, notes TEXT NOT NULL DEFAULT '')"""),
    ("eco_inventory", """CREATE TABLE IF NOT EXISTS eco_inventory (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, item_key TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity >= 0), metadata TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (guild_id, user_id, item_key))"""),
    # --- métiers -------------------------------------------------------------------
    ("eco_jobs", """CREATE TABLE IF NOT EXISTS eco_jobs (
        job_key TEXT PRIMARY KEY, name TEXT NOT NULL, command TEXT NOT NULL,
        price INTEGER NOT NULL CHECK (price > 0), currency TEXT NOT NULL,
        price_status TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
        claim_interval INTEGER CHECK (claim_interval IS NULL OR claim_interval > 0),
        claim_min INTEGER CHECK (claim_min IS NULL OR claim_min >= 0),
        claim_max INTEGER CHECK (claim_max IS NULL OR claim_max >= 0),
        active INTEGER NOT NULL DEFAULT 1)"""),
    ("eco_user_jobs", """CREATE TABLE IF NOT EXISTS eco_user_jobs (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, job_key TEXT NOT NULL,
        purchased_at INTEGER NOT NULL, PRIMARY KEY (guild_id, user_id))"""),
    ("eco_cooldowns", """CREATE TABLE IF NOT EXISTS eco_cooldowns (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, command TEXT NOT NULL,
        available_at INTEGER NOT NULL, PRIMARY KEY (guild_id, user_id, command))"""),
    # --- état du joueur ------------------------------------------------------------
    ("eco_criminality", """CREATE TABLE IF NOT EXISTS eco_criminality (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        value REAL NOT NULL CHECK (value >= 0 AND value <= 100), updated_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id))"""),
    ("eco_prison", """CREATE TABLE IF NOT EXISTS eco_prison (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, release_at INTEGER NOT NULL,
        reason TEXT NOT NULL DEFAULT '', jailed_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id))"""),
    ("eco_illegal_log", """CREATE TABLE IF NOT EXISTS eco_illegal_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL, activity TEXT NOT NULL, created_at INTEGER NOT NULL,
        handled INTEGER NOT NULL DEFAULT 0)"""),
    ("idx illegal", "CREATE INDEX IF NOT EXISTS idx_eco_illegal ON eco_illegal_log (guild_id, handled, created_at)"),
    ("eco_prestige", """CREATE TABLE IF NOT EXISTS eco_prestige (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        value REAL NOT NULL CHECK (value >= 0 AND value <= 100), last_update INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id))"""),
    ("eco_insurance", """CREATE TABLE IF NOT EXISTS eco_insurance (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, expires_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id))"""),
    ("eco_bank_protection", """CREATE TABLE IF NOT EXISTS eco_bank_protection (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, expires_at INTEGER NOT NULL,
        banker_id INTEGER NOT NULL, PRIMARY KEY (guild_id, user_id))"""),
    ("eco_contracts", """CREATE TABLE IF NOT EXISTS eco_contracts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        assassin_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
        deadline INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open',
        created_at INTEGER NOT NULL)"""),
    ("idx contracts", "CREATE INDEX IF NOT EXISTS idx_eco_contracts ON eco_contracts (guild_id, assassin_id, status)"),
    # --- marché entre joueurs -----------------------------------------------------
    ("eco_market_listings", """CREATE TABLE IF NOT EXISTS eco_market_listings (
        listing_id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        seller_id INTEGER NOT NULL, item_key TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity > 0),
        price INTEGER NOT NULL CHECK (price > 0), currency TEXT NOT NULL DEFAULT 'argent',
        status TEXT NOT NULL DEFAULT 'active', buyer_id INTEGER,
        created_at INTEGER NOT NULL, closed_at INTEGER)"""),
    ("idx listings", "CREATE INDEX IF NOT EXISTS idx_eco_listings ON eco_market_listings (guild_id, status)"),
    # --- WINNESTORE (rotation) ---------------------------------------------------
    ("eco_store_rotation", """CREATE TABLE IF NOT EXISTS eco_store_rotation (
        guild_id INTEGER PRIMARY KEY, rotation_at INTEGER NOT NULL, next_at INTEGER NOT NULL)"""),
    ("eco_store_stock", """CREATE TABLE IF NOT EXISTS eco_store_stock (
        guild_id INTEGER NOT NULL, item_key TEXT NOT NULL,
        quantity INTEGER CHECK (quantity IS NULL OR quantity >= 0),
        visible INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (guild_id, item_key))"""),
    # --- MARKET (boutique de serveur) ---------------------------------------------
    ("eco_server_items", """CREATE TABLE IF NOT EXISTS eco_server_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
        price INTEGER NOT NULL CHECK (price > 0), currency TEXT NOT NULL,
        quantity INTEGER CHECK (quantity IS NULL OR quantity >= 0),
        kind TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
        created_at INTEGER NOT NULL)"""),
    ("eco_server_orders", """CREATE TABLE IF NOT EXISTS eco_server_orders (
        order_id TEXT PRIMARY KEY, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        item_id INTEGER NOT NULL, price INTEGER NOT NULL, currency TEXT NOT NULL,
        status TEXT NOT NULL, created_at INTEGER NOT NULL)"""),
    # --- GÂCHA / BOX / cartes -----------------------------------------------------
    ("eco_gacha", """CREATE TABLE IF NOT EXISTS eco_gacha (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, window_start INTEGER NOT NULL,
        pulls_used INTEGER NOT NULL DEFAULT 0 CHECK (pulls_used >= 0),
        PRIMARY KEY (guild_id, user_id))"""),
    ("eco_box_config", """CREATE TABLE IF NOT EXISTS eco_box_config (
        guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL,
        next_at INTEGER NOT NULL DEFAULT 0)"""),
    ("eco_boxes", """CREATE TABLE IF NOT EXISTS eco_boxes (
        box_id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL, message_id INTEGER, status TEXT NOT NULL DEFAULT 'open',
        opened_by INTEGER, reward TEXT, created_at INTEGER NOT NULL, next_at INTEGER NOT NULL)"""),
    ("uniq open box", "CREATE UNIQUE INDEX IF NOT EXISTS uniq_eco_open_box ON eco_boxes (guild_id) WHERE status='open'"),
    ("eco_cards", """CREATE TABLE IF NOT EXISTS eco_cards (
        card_id TEXT PRIMARY KEY, guild_id INTEGER NOT NULL, owner_id INTEGER NOT NULL,
        reward TEXT NOT NULL, signature TEXT NOT NULL, created_at INTEGER NOT NULL,
        expires_at INTEGER, redeemed_at INTEGER)"""),
    # --- popularité / quêtes ------------------------------------------------------
    ("eco_popularity", """CREATE TABLE IF NOT EXISTS eco_popularity (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        points INTEGER NOT NULL DEFAULT 0 CHECK (points >= 0), PRIMARY KEY (guild_id, user_id))"""),
    ("eco_pop_board", """CREATE TABLE IF NOT EXISTS eco_pop_board (
        guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, message_id INTEGER)"""),
    ("eco_quest_templates", """CREATE TABLE IF NOT EXISTS eco_quest_templates (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, period TEXT NOT NULL,
        metric TEXT NOT NULL, title TEXT NOT NULL, target INTEGER NOT NULL CHECK (target > 0),
        reward_currency TEXT NOT NULL, reward_amount INTEGER NOT NULL CHECK (reward_amount >= 0),
        active INTEGER NOT NULL DEFAULT 1)"""),
    ("eco_quests", """CREATE TABLE IF NOT EXISTS eco_quests (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        period TEXT NOT NULL, template_id INTEGER NOT NULL, metric TEXT NOT NULL,
        title TEXT NOT NULL, progress INTEGER NOT NULL DEFAULT 0, target INTEGER NOT NULL,
        reward_currency TEXT NOT NULL, reward_amount INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'active', expires_at INTEGER NOT NULL)"""),
    ("idx quests", "CREATE INDEX IF NOT EXISTS idx_eco_quests ON eco_quests (guild_id, user_id, period, status)"),
    # --- file d'envoi (DM, notifications) -----------------------------------------
    ("eco_outbox", """CREATE TABLE IF NOT EXISTS eco_outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        kind TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)"""),
    ("idx outbox", "CREATE INDEX IF NOT EXISTS idx_eco_outbox ON eco_outbox (status, created_at)"),
]

_V2 = [
    # --- familles (caisse commune en Argent ; solde NÉGATIF = dette, autorisé ici seulement) ------
    ("eco_families", """CREATE TABLE IF NOT EXISTS eco_families (
        family_id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        name TEXT NOT NULL, name_key TEXT NOT NULL, leader_id INTEGER NOT NULL,
        balance INTEGER NOT NULL DEFAULT 0, next_due_at INTEGER, created_at INTEGER NOT NULL,
        UNIQUE (guild_id, name_key))"""),
    ("eco_family_members", """CREATE TABLE IF NOT EXISTS eco_family_members (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, family_id INTEGER NOT NULL,
        grade TEXT NOT NULL CHECK (grade IN ('chef','majeur','membre')), joined_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id))"""),
    ("idx fam members", "CREATE INDEX IF NOT EXISTS idx_eco_fam_members ON eco_family_members (family_id)"),
    ("eco_family_ledger", """CREATE TABLE IF NOT EXISTS eco_family_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, family_id INTEGER NOT NULL,
        user_id INTEGER, kind TEXT NOT NULL, amount INTEGER NOT NULL, created_at INTEGER NOT NULL)"""),
    ("eco_family_invites", """CREATE TABLE IF NOT EXISTS eco_family_invites (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, family_id INTEGER NOT NULL,
        inviter_id INTEGER NOT NULL, expires_at INTEGER NOT NULL, PRIMARY KEY (guild_id, user_id))"""),
    ("eco_meta", """CREATE TABLE IF NOT EXISTS eco_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"""),
    # --- activité mensuelle (messages, vocal) pour le Ballon d'Or --------------------------------
    ("eco_activity", """CREATE TABLE IF NOT EXISTS eco_activity (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, month TEXT NOT NULL,
        messages INTEGER NOT NULL DEFAULT 0, voice_minutes INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, month))"""),
    # --- Ballon d'Or mensuel --------------------------------------------------------------------
    ("eco_ballon_config", """CREATE TABLE IF NOT EXISTS eco_ballon_config (
        guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, finalist_role_id INTEGER)"""),
    ("eco_ballon_events", """CREATE TABLE IF NOT EXISTS eco_ballon_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, month TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT 'announced', announce_at INTEGER NOT NULL, vote_start INTEGER NOT NULL,
        vote_end INTEGER NOT NULL, results_at INTEGER NOT NULL, announce_msg_id INTEGER, vote_msg_id INTEGER,
        created_at INTEGER NOT NULL, UNIQUE (guild_id, month))"""),
    ("eco_ballon_candidates", """CREATE TABLE IF NOT EXISTS eco_ballon_candidates (
        event_id INTEGER NOT NULL, user_id INTEGER NOT NULL, finalist INTEGER NOT NULL DEFAULT 0,
        stats TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (event_id, user_id))"""),
    ("eco_ballon_votes", """CREATE TABLE IF NOT EXISTS eco_ballon_votes (
        event_id INTEGER NOT NULL, voter_id INTEGER NOT NULL, candidate_id INTEGER NOT NULL,
        created_at INTEGER NOT NULL, PRIMARY KEY (event_id, voter_id, candidate_id))"""),
    ("eco_ballon_awards", """CREATE TABLE IF NOT EXISTS eco_ballon_awards (
        event_id INTEGER NOT NULL, distinction TEXT NOT NULL, user_id INTEGER, family_id INTEGER,
        created_at INTEGER NOT NULL, PRIMARY KEY (event_id, distinction))"""),
    ("eco_ballon_rewards", """CREATE TABLE IF NOT EXISTS eco_ballon_rewards (
        event_id INTEGER NOT NULL, user_id INTEGER NOT NULL, kind TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY (event_id, user_id, kind))"""),
    ("eco_ballon_roles", """CREATE TABLE IF NOT EXISTS eco_ballon_roles (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role_id INTEGER NOT NULL, event_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id, event_id))"""),
    # --- mini-jeux : historique + protection contre la double participation -------------------
    ("eco_game_history", """CREATE TABLE IF NOT EXISTS eco_game_history (
        game_id TEXT PRIMARY KEY, guild_id INTEGER NOT NULL, game TEXT NOT NULL,
        participants TEXT NOT NULL, winners TEXT NOT NULL, reward TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL)"""),
    ("eco_game_lock", """CREATE TABLE IF NOT EXISTS eco_game_lock (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, game_id TEXT NOT NULL, expires_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id))"""),
]

MIGRATIONS = {1: _V1, 2: _V2}


def _backup(db_path: str) -> None:
    try:
        if db_path and os.path.exists(db_path):
            os.makedirs("backups", exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            shutil.copy2(db_path, f"backups/eco_v2_pre_migration_{stamp}.db")
    except OSError:
        pass


def _column_exists(db: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r[1] == column for r in db.execute(f"PRAGMA table_info({table})").fetchall())


def current_version(db: sqlite3.Connection) -> int:
    db.execute("CREATE TABLE IF NOT EXISTS eco_schema (version INTEGER NOT NULL)")
    row = db.execute("SELECT MAX(version) FROM eco_schema").fetchone()
    return int(row[0] or 0)


def _seed(db: sqlite3.Connection) -> None:
    for key, name, cmd, price, cur, status, desc in catalog.JOBS:
        db.execute(
            "INSERT OR IGNORE INTO eco_jobs (job_key,name,command,price,currency,price_status,description) "
            "VALUES (?,?,?,?,?,?,?)", (key, name, cmd, price, cur, status, desc))
    for key, name, cat, rarity in catalog.WINNESTORE_ITEMS:
        db.execute(
            "INSERT OR IGNORE INTO eco_items (item_key,name,category,rarity,source) VALUES (?,?,?,?,'winnestore')",
            (key, name, cat, rarity))
    for key, name, cat, rarity in catalog.SPECIAL_ITEMS:
        db.execute(
            "INSERT OR IGNORE INTO eco_items (item_key,name,category,rarity,source,notes) VALUES (?,?,?,?,'special',"
            "'Réservé à l''événement de Noël, via une carte spéciale ; jamais dans le stock normal.')",
            (key, name, cat, rarity))
    for key, name, price, status, notes in catalog.XMAS_ITEMS:
        db.execute(
            "INSERT OR IGNORE INTO eco_items (item_key,name,category,rarity,source,price_flocons,price_status,notes) "
            "VALUES (?,?,'Noël','','xmas',?,?,?)", (key, name, price, status, notes))


def init_db(db: sqlite3.Connection, db_path: str | None = None) -> int:
    """Applique les migrations en attente (idempotent). Retourne la version courante."""
    version = current_version(db)
    if version < SCHEMA_VERSION:
        _backup(db_path or "")
    for target in range(version + 1, SCHEMA_VERSION + 1):
        for label, sql in MIGRATIONS[target]:
            if label.startswith("ALTER users "):
                column = label.split()[-1]
                if _column_exists(db, "users", column):
                    continue
            db.execute(sql)
        db.execute("INSERT INTO eco_schema (version) VALUES (?)", (target,))
        db.commit()
    _seed(db)
    db.commit()
    return SCHEMA_VERSION
