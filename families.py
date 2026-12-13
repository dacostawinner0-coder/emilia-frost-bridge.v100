"""Familles v2 (cahier §10.1) : caisse commune en Argent, grades chef / majeur / membre.

Règles confirmées : création 4 500 Argent ; chef et majeur retirent de la caisse, les membres
déposent seulement ; cotisation fixe 126 Argent ; caisse incapable de payer => **dette négative**
(jamais de prélèvement automatique sur les membres) ; chef invite / retire / promeut au grade Majeur.
Non définis (donc configurables, jamais inventés) : nombre maximal de membres, intervalle de la
cotisation, critère de « Meilleure famille ».
"""
from __future__ import annotations

import sqlite3

from . import params, service as s
from .catalog import ARGENT

CREATE_COST = 4500
DUES_AMOUNT = 126
INVITE_TTL = 24 * 3600           # garde technique : une invitation non acceptée expire
NAME_MAX = 32


def _key(name: str) -> str:
    return " ".join(name.split()).casefold()


def _clean_name(name: str) -> str:
    name = " ".join(name.split())
    if not 2 <= len(name) <= NAME_MAX:
        raise s.EconomyError(f"Le nom d'une famille doit faire entre 2 et {NAME_MAX} caractères.")
    if "@" in name or "`" in name:
        raise s.EconomyError("Caractères interdits dans le nom (@ et `).")
    return name


def membership(db, g, u):
    return db.execute("SELECT * FROM eco_family_members WHERE guild_id=? AND user_id=?", (g, u)).fetchone()


def family(db, g, family_id):
    return db.execute("SELECT * FROM eco_families WHERE guild_id=? AND family_id=?", (g, family_id)).fetchone()


def family_of(db, g, u):
    m = membership(db, g, u)
    return family(db, g, m["family_id"]) if m else None


def _ledger(db, g, fid, u, kind, amount, now):
    db.execute("INSERT INTO eco_family_ledger (guild_id,family_id,user_id,kind,amount,created_at) VALUES (?,?,?,?,?,?)",
               (g, fid, u, kind, amount, now))


def create(db, g, u, name, op_id=None, now=None) -> int:
    now = s._now(now)
    name = _clean_name(name)
    with s.transaction(db):
        s.claim_op(db, op_id, g, u, "family_create", now)
        s.assert_free(db, g, u, now)
        if membership(db, g, u):
            raise s.EconomyError("Tu fais déjà partie d'une famille.")
        if db.execute("SELECT 1 FROM eco_families WHERE guild_id=? AND name_key=?", (g, _key(name))).fetchone():
            raise s.EconomyError("Ce nom de famille est déjà pris.")
        s._adjust(db, g, u, ARGENT, -CREATE_COST, "family_create", name, now)
        interval = params.get(db, g, "family_dues_interval_s")
        cur = db.execute("INSERT INTO eco_families (guild_id,name,name_key,leader_id,next_due_at,created_at) VALUES (?,?,?,?,?,?)",
                         (g, name, _key(name), u, now + interval if interval else None, now))
        fid = cur.lastrowid
        db.execute("INSERT INTO eco_family_members (guild_id,user_id,family_id,grade,joined_at) VALUES (?,?,?,'chef',?)",
                   (g, u, fid, now))
        _ledger(db, g, fid, u, "creation", -CREATE_COST, now)
        s._journal(db, g, u, f"Création de la famille « {name} » ({CREATE_COST} Argent)", now)
    return fid


def member_count(db, fid) -> int:
    return db.execute("SELECT COUNT(*) FROM eco_family_members WHERE family_id=?", (fid,)).fetchone()[0]


def invite(db, g, chef, target, now=None) -> dict:
    now = s._now(now)
    if chef == target:
        raise s.InvalidTarget("Tu ne peux pas t'inviter toi-même.")
    with s.transaction(db):
        m = membership(db, g, chef)
        if not m or m["grade"] != "chef":
            raise s.EconomyError("Seul le chef peut inviter.")
        if membership(db, g, target):
            raise s.EconomyError("Ce membre est déjà dans une famille.")
        limit = params.get(db, g, "family_max_members")
        if limit is not None and member_count(db, m["family_id"]) >= limit:
            raise s.EconomyError(f"La famille est pleine ({limit} membres).")
        db.execute("INSERT INTO eco_family_invites (guild_id,user_id,family_id,inviter_id,expires_at) VALUES (?,?,?,?,?) "
                   "ON CONFLICT(guild_id,user_id) DO UPDATE SET family_id=excluded.family_id, inviter_id=excluded.inviter_id, "
                   "expires_at=excluded.expires_at", (g, target, m["family_id"], chef, now + INVITE_TTL))
        fam = family(db, g, m["family_id"])
    return {"family": fam["name"], "expires_at": now + INVITE_TTL}


def accept_invite(db, g, u, now=None) -> str:
    now = s._now(now)
    with s.transaction(db):
        inv = db.execute("SELECT * FROM eco_family_invites WHERE guild_id=? AND user_id=? AND expires_at>?", (g, u, now)).fetchone()
        if not inv:
            raise s.NotAvailable("Aucune invitation valide.")
        if membership(db, g, u):
            raise s.EconomyError("Tu fais déjà partie d'une famille.")
        fam = family(db, g, inv["family_id"])
        if not fam:
            raise s.NotAvailable("Cette famille n'existe plus.")
        limit = params.get(db, g, "family_max_members")
        if limit is not None and member_count(db, fam["family_id"]) >= limit:
            raise s.EconomyError("La famille est pleine.")
        db.execute("DELETE FROM eco_family_invites WHERE guild_id=? AND user_id=?", (g, u))
        db.execute("INSERT INTO eco_family_members (guild_id,user_id,family_id,grade,joined_at) VALUES (?,?,?,'membre',?)",
                   (g, u, fam["family_id"], now))
        _ledger(db, g, fam["family_id"], u, "arrivée", 0, now)
    return fam["name"]


def leave(db, g, u, now=None) -> str:
    now = s._now(now)
    with s.transaction(db):
        m = membership(db, g, u)
        if not m:
            raise s.EconomyError("Tu n'es dans aucune famille.")
        fam = family(db, g, m["family_id"])
        others = member_count(db, fam["family_id"]) - 1
        if m["grade"] == "chef" and others > 0:
            raise s.EconomyError("Le chef ne peut pas partir tant qu'il reste des membres : retire-les ou transmets "
                                 "la direction (`!family chef @membre`).")
        db.execute("DELETE FROM eco_family_members WHERE guild_id=? AND user_id=?", (g, u))
        if others == 0:     # dernière personne : dissolution ; une caisse positive est rendue, une dette s'éteint
            if fam["balance"] > 0:
                s._adjust(db, g, u, ARGENT, fam["balance"], "family_dissolution", fam["name"], now)
            db.execute("DELETE FROM eco_families WHERE family_id=?", (fam["family_id"],))
            return f"{fam['name']} (dissoute)"
        _ledger(db, g, fam["family_id"], u, "départ", 0, now)
    return fam["name"]


def kick(db, g, chef, target, now=None) -> None:
    now = s._now(now)
    if chef == target:
        raise s.InvalidTarget("Utilise `!family leave` pour partir.")
    with s.transaction(db):
        m = membership(db, g, chef)
        t = membership(db, g, target)
        if not m or m["grade"] != "chef":
            raise s.EconomyError("Seul le chef peut retirer un membre.")
        if not t or t["family_id"] != m["family_id"]:
            raise s.InvalidTarget("Ce membre n'est pas dans ta famille.")
        db.execute("DELETE FROM eco_family_members WHERE guild_id=? AND user_id=?", (g, target))
        _ledger(db, g, m["family_id"], target, "exclusion", 0, now)


def set_grade(db, g, chef, target, grade, now=None) -> None:
    if grade not in ("majeur", "membre"):
        raise s.EconomyError("Grade inconnu (majeur ou membre).")
    if chef == target:
        raise s.InvalidTarget("Cible invalide.")
    with s.transaction(db):
        m = membership(db, g, chef)
        t = membership(db, g, target)
        if not m or m["grade"] != "chef":
            raise s.EconomyError("Seul le chef peut changer les grades.")
        if not t or t["family_id"] != m["family_id"]:
            raise s.InvalidTarget("Ce membre n'est pas dans ta famille.")
        db.execute("UPDATE eco_family_members SET grade=? WHERE guild_id=? AND user_id=?", (grade, g, target))


def transfer_leadership(db, g, chef, target, now=None) -> None:
    with s.transaction(db):
        m = membership(db, g, chef)
        t = membership(db, g, target)
        if not m or m["grade"] != "chef":
            raise s.EconomyError("Seul le chef peut transmettre la direction.")
        if chef == target or not t or t["family_id"] != m["family_id"]:
            raise s.InvalidTarget("Cible invalide.")
        db.execute("UPDATE eco_family_members SET grade='majeur' WHERE guild_id=? AND user_id=?", (g, chef))
        db.execute("UPDATE eco_family_members SET grade='chef' WHERE guild_id=? AND user_id=?", (g, target))
        db.execute("UPDATE eco_families SET leader_id=? WHERE family_id=?", (target, m["family_id"]))


def deposit(db, g, u, amount, op_id=None, now=None) -> int:
    now = s._now(now)
    if not isinstance(amount, int) or amount <= 0:
        raise s.EconomyError("Montant invalide.")
    with s.transaction(db):
        s.claim_op(db, op_id, g, u, "family_deposit", now)
        s.assert_free(db, g, u, now)
        m = membership(db, g, u)
        if not m:
            raise s.EconomyError("Tu n'es dans aucune famille.")
        s._adjust(db, g, u, ARGENT, -amount, "family_deposit", str(m["family_id"]), now)
        db.execute("UPDATE eco_families SET balance=balance+? WHERE family_id=?", (amount, m["family_id"]))
        _ledger(db, g, m["family_id"], u, "dépôt", amount, now)
        return family(db, g, m["family_id"])["balance"]


def withdraw(db, g, u, amount, op_id=None, now=None) -> int:
    now = s._now(now)
    if not isinstance(amount, int) or amount <= 0:
        raise s.EconomyError("Montant invalide.")
    with s.transaction(db):
        s.claim_op(db, op_id, g, u, "family_withdraw", now)
        s.assert_free(db, g, u, now)
        m = membership(db, g, u)
        if not m:
            raise s.EconomyError("Tu n'es dans aucune famille.")
        if m["grade"] not in ("chef", "majeur"):
            raise s.EconomyError("Seuls le chef et les majeurs peuvent retirer de la caisse.")
        cur = db.execute("UPDATE eco_families SET balance=balance-? WHERE family_id=? AND balance>=?",
                         (amount, m["family_id"], amount))
        if cur.rowcount != 1:
            raise s.InsufficientFunds("caisse familiale")      # jamais de retrait dans une dette
        s._adjust(db, g, u, ARGENT, amount, "family_withdraw", str(m["family_id"]), now)
        _ledger(db, g, m["family_id"], u, "retrait", -amount, now)
        return family(db, g, m["family_id"])["balance"]


def charge_dues(db, now=None) -> int:
    """Prélève la cotisation de 126 sur la CAISSE (dette négative possible). Idempotent par échéance."""
    now = s._now(now)
    charged = 0
    with s.transaction(db):
        for fam in db.execute("SELECT * FROM eco_families WHERE next_due_at IS NOT NULL AND next_due_at<=?", (now,)).fetchall():
            interval = params.get(db, fam["guild_id"], "family_dues_interval_s")
            if not interval:
                db.execute("UPDATE eco_families SET next_due_at=NULL WHERE family_id=?", (fam["family_id"],))
                continue
            due = fam["next_due_at"]
            periods = (now - due) // interval + 1
            # une échéance manquée (bot arrêté) est rattrapée ; jamais de doublon car next_due_at avance
            amount = DUES_AMOUNT * periods
            db.execute("UPDATE eco_families SET balance=balance-?, next_due_at=? WHERE family_id=?",
                       (amount, due + periods * interval, fam["family_id"]))
            _ledger(db, fam["guild_id"], fam["family_id"], None, "cotisation", -amount, now)
            charged += 1
    return charged


def start_dues(db, g, now=None) -> None:
    """Après configuration de l'intervalle : planifie les familles qui n'ont pas d'échéance."""
    now = s._now(now)
    interval = params.get(db, g, "family_dues_interval_s")
    with s.transaction(db):
        if interval:
            db.execute("UPDATE eco_families SET next_due_at=? WHERE guild_id=? AND next_due_at IS NULL", (now + interval, g))
        else:
            db.execute("UPDATE eco_families SET next_due_at=NULL WHERE guild_id=?", (g,))


def stats(db, g, fid) -> dict:
    fam = family(db, g, fid)
    members = [r["user_id"] for r in db.execute("SELECT user_id FROM eco_family_members WHERE family_id=?", (fid,))]
    pop = 0
    for uid in members:
        pop += s.popularity(db, g, uid)
    return {"name": fam["name"], "balance": fam["balance"], "members": len(members), "popularity": pop}


def ranking(db, g, metric="balance"):
    rows = [stats(db, g, r["family_id"]) | {"family_id": r["family_id"]}
            for r in db.execute("SELECT family_id FROM eco_families WHERE guild_id=?", (g,))]
    key = metric if metric in ("balance", "members", "popularity") else "balance"
    return sorted(rows, key=lambda r: (-r[key], -r["members"], r["name"].casefold()))


def best_family(db, g):
    metric = params.get(db, g, "best_family_metric")
    if metric is None:
        raise params.NotConfigured(["best_family_metric"])
    rows = ranking(db, g, metric)
    return rows[0] if rows else None


def import_legacy(db) -> int:
    """Copie (une seule fois) les anciennes familles et leurs membres. N'efface rien du legacy."""
    done = db.execute("SELECT 1 FROM eco_meta WHERE key='legacy_families_imported'").fetchone()
    if done:
        return 0
    imported = 0
    try:
        legacy = db.execute("SELECT * FROM families").fetchall()
    except sqlite3.OperationalError:
        return 0
    with s.transaction(db):
        for f in legacy:
            key = _key(f["name"])
            if db.execute("SELECT 1 FROM eco_families WHERE guild_id=? AND name_key=?", (f["guild_id"], key)).fetchone():
                continue
            cur = db.execute("INSERT INTO eco_families (guild_id,name,name_key,leader_id,balance,created_at) VALUES (?,?,?,?,?,?)",
                             (f["guild_id"], f["name"], key, f["leader_id"], max(0, f["treasury"]), f["created_at"]))
            fid = cur.lastrowid
            members = db.execute("SELECT user_id, family_role FROM users WHERE guild_id=? AND family_id=?",
                                 (f["guild_id"], f["id"])).fetchall()
            ids = {m["user_id"] for m in members} | {f["leader_id"]}
            for uid in ids:
                role = next((m["family_role"] for m in members if m["user_id"] == uid), None) or ""
                grade = "chef" if uid == f["leader_id"] else ("majeur" if ("co" in role.lower() or "major" in role.lower()) else "membre")
                db.execute("INSERT OR IGNORE INTO eco_family_members (guild_id,user_id,family_id,grade,joined_at) VALUES (?,?,?,?,?)",
                           (f["guild_id"], uid, fid, grade, f["created_at"]))
            imported += 1
        db.execute("INSERT INTO eco_meta (key,value) VALUES ('legacy_families_imported','1')")
    return imported
