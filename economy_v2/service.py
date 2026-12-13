"""Couche de services atomiques de l'économie v2.

Toutes les fonctions publiques ouvrent leur propre transaction `BEGIN IMMEDIATE` (ou
réutilisent celle de l'appelant via les helpers privés `_xxx`). Aucune dépendance à
discord : ce module est testable avec un simple `sqlite3.connect(":memory:")`.
Les montants et identifiants sont toujours relus/validés en base.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import random
import sqlite3
import time
import uuid
from contextlib import contextmanager

from . import catalog, params
from .catalog import ARGENT, FLOCONS, FROST, CURRENCY_COLUMN
from .params import NotConfigured


# ══════════════════════════════════════════════════════════════════════════
#  Erreurs
# ══════════════════════════════════════════════════════════════════════════
class EconomyError(Exception):
    """Erreur métier affichable telle quelle au joueur."""


class InsufficientFunds(EconomyError):
    def __init__(self, currency: str):
        self.currency = currency
        super().__init__(f"Solde insuffisant en {currency}.")


class DuplicateOperation(EconomyError):
    pass


class Jailed(EconomyError):
    def __init__(self, release_at: int):
        self.release_at = release_at
        super().__init__("Tu es en prison : les activités économiques sont bloquées.")


class OnCooldown(EconomyError):
    def __init__(self, remaining: int):
        self.remaining = remaining
        super().__init__(f"Disponible dans {remaining} s.")


class WrongJob(EconomyError):
    def __init__(self, needed: str):
        self.needed = needed
        super().__init__(f"Ce métier est requis : {needed}.")


class InvalidTarget(EconomyError):
    pass


class NotAvailable(EconomyError):
    pass


class QuotaReached(EconomyError):
    def __init__(self, resets_at: int):
        self.resets_at = resets_at
        super().__init__("Quota atteint pour cette fenêtre.")


# ══════════════════════════════════════════════════════════════════════════
#  Primitives
# ══════════════════════════════════════════════════════════════════════════
def _now(now: int | None = None) -> int:
    return int(time.time()) if now is None else int(now)


@contextmanager
def transaction(db: sqlite3.Connection):
    """Transaction écrivain immédiate. Valide ce qui était en attente avant d'ouvrir."""
    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()


def _ensure_user(db, g: int, u: int) -> None:
    db.execute("INSERT OR IGNORE INTO users (guild_id, user_id) VALUES (?, ?)", (g, u))


def claim_op(db, op_id: str | None, g: int, u: int, kind: str, now: int | None = None) -> None:
    """Idempotence : une même opération (double clic, rejeu) n'est traitée qu'une fois."""
    if not op_id:
        return
    try:
        db.execute("INSERT INTO eco_ops (op_id,guild_id,user_id,kind,created_at) VALUES (?,?,?,?,?)",
                   (str(op_id), g, u, kind, _now(now)))
    except sqlite3.IntegrityError as exc:
        raise DuplicateOperation("Cette opération a déjà été traitée.") from exc


def _tx_log(db, g, u, kind, currency, amount, ref="", now=None) -> str:
    tx_id = uuid.uuid4().hex
    db.execute("INSERT INTO eco_tx (tx_id,guild_id,user_id,kind,currency,amount,ref,created_at) "
               "VALUES (?,?,?,?,?,?,?,?)", (tx_id, g, u, kind, currency, amount, ref, _now(now)))
    if currency == ARGENT:   # miroir dans le journal legacy pour les tableaux de bord existants
        try:
            db.execute("INSERT INTO transactions (guild_id,user_id,action,amount,created_at) VALUES (?,?,?,?,?)",
                       (g, u, kind, amount, _now(now)))
        except sqlite3.OperationalError:
            pass
    return tx_id


def _adjust(db, g, u, currency, delta, kind, ref="", now=None) -> None:
    """Crédite/débite UNE monnaie. Le débit est conditionnel (jamais de solde négatif)."""
    if currency not in CURRENCY_COLUMN:
        raise EconomyError("Monnaie inconnue.")
    if not isinstance(delta, int) or isinstance(delta, bool):
        raise EconomyError("Montant invalide.")
    if delta == 0:
        return None
    col = CURRENCY_COLUMN[currency]
    _ensure_user(db, g, u)
    if delta < 0:
        cur = db.execute(
            f"UPDATE users SET {col}={col}+? WHERE guild_id=? AND user_id=? AND {col}>=?",
            (delta, g, u, -delta))
        if cur.rowcount != 1:
            raise InsufficientFunds(currency)
    else:
        db.execute(f"UPDATE users SET {col}={col}+? WHERE guild_id=? AND user_id=?", (delta, g, u))
    return _tx_log(db, g, u, kind, currency, delta, ref, now)


def _journal(db, g, u, text, now=None) -> None:
    """Journal privé des opérations financières/administratives (envoyé par la file d'envoi, sans donnée sensible)."""
    db.execute("INSERT INTO eco_outbox (guild_id,user_id,kind,payload,created_at) VALUES (?,?,?,?,?)",
               (g, u, "journal", json.dumps({"text": text[:500]}, ensure_ascii=False), _now(now)))


def adjust(db, g, u, currency, delta, kind, ref="", op_id=None, now=None) -> None:
    with transaction(db):
        claim_op(db, op_id, g, u, kind, now)
        _adjust(db, g, u, currency, delta, kind, ref, now)
        if kind == "admin_give":
            _journal(db, g, u, f"Crédit administratif {delta:+d} {currency} ({ref})", now)


def balances(db, g, u) -> dict:
    _ensure_user(db, g, u)
    db.commit()
    row = db.execute("SELECT wallet, bank, frost, flocons FROM users WHERE guild_id=? AND user_id=?", (g, u)).fetchone()
    return {ARGENT: row[0], "bank": row[1], FROST: row[2], FLOCONS: row[3]}


# ── Transfert ─────────────────────────────────────────────────────────────────
def transfer(db, g, sender, receiver, amount, currency=ARGENT, op_id=None, now=None) -> None:
    if sender == receiver:
        raise InvalidTarget("Impossible de se transférer de l'argent à soi-même.")
    if not isinstance(amount, int) or amount <= 0:
        raise EconomyError("Le montant doit être un entier positif.")
    with transaction(db):
        claim_op(db, op_id, g, sender, "transfer", now)
        _adjust(db, g, sender, currency, -amount, "transfer_out", f"to:{receiver}", now)
        _adjust(db, g, receiver, currency, amount, "transfer_in", f"from:{sender}", now)


# ── Conversion Argent ↔ Frost (650 Argent = 1 Frost, sans frais) ─────────────
def convert(db, g, u, direction: str, amount: int, op_id=None, now=None) -> dict:
    """direction : 'argent_to_frost' (amount en Argent) ou 'frost_to_argent' (amount en Frost)."""
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise EconomyError("Le montant doit être un entier positif.")
    if direction == "argent_to_frost":
        credited = amount // catalog.ARGENT_PER_FROST
        if credited < 1:
            raise EconomyError(f"Il faut au moins {catalog.ARGENT_PER_FROST} Argent pour obtenir 1 Frost.")
        debited = credited * catalog.ARGENT_PER_FROST     # le reste (< 650) n'est pas débité
        src, dst = ARGENT, FROST
    elif direction == "frost_to_argent":
        debited, credited = amount, amount * catalog.ARGENT_PER_FROST
        src, dst = FROST, ARGENT
    else:
        raise EconomyError("Sens de conversion inconnu.")
    with transaction(db):
        claim_op(db, op_id, g, u, "convert", now)
        assert_free(db, g, u, now)
        receipt = _adjust(db, g, u, src, -debited, "convert_out", direction, now)
        _adjust(db, g, u, dst, credited, "convert_in", direction, now)
        _journal(db, g, u, f"Conversion {debited} {src} → {credited} {dst}", now)
    return {"direction": direction, "debited": debited, "credited": credited,
            "from": src, "to": dst, "receipt": receipt[:10].upper()}


# ── Inventaire ─────────────────────────────────────────────────────────────────
def _add_item(db, g, u, key, qty=1) -> None:
    if qty <= 0:
        raise EconomyError("Quantité invalide.")
    db.execute("INSERT INTO eco_inventory (guild_id,user_id,item_key,quantity) VALUES (?,?,?,?) "
               "ON CONFLICT(guild_id,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity",
               (g, u, key, qty))


def _remove_item(db, g, u, key, qty=1) -> None:
    cur = db.execute("UPDATE eco_inventory SET quantity=quantity-? WHERE guild_id=? AND user_id=? "
                     "AND item_key=? AND quantity>=?", (qty, g, u, key, qty))
    if cur.rowcount != 1:
        raise NotAvailable("Tu ne possèdes pas cet objet.")
    db.execute("DELETE FROM eco_inventory WHERE guild_id=? AND user_id=? AND item_key=? AND quantity=0",
               (g, u, key))


def add_item(db, g, u, key, qty=1) -> None:
    with transaction(db):
        _add_item(db, g, u, key, qty)


def item_qty(db, g, u, key) -> int:
    row = db.execute("SELECT quantity FROM eco_inventory WHERE guild_id=? AND user_id=? AND item_key=?",
                     (g, u, key)).fetchone()
    return int(row[0]) if row else 0


def inventory(db, g, u) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT i.item_key, i.quantity, COALESCE(e.name, i.item_key) AS name, COALESCE(e.rarity,'') AS rarity "
        "FROM eco_inventory i LEFT JOIN eco_items e ON e.item_key=i.item_key "
        "WHERE i.guild_id=? AND i.user_id=? ORDER BY name", (g, u)).fetchall()


def item_info(db, key):
    return db.execute("SELECT * FROM eco_items WHERE item_key=?", (key,)).fetchone()


# ── Cooldowns persistés (survivent aux redémarrages) ───────────────────────────
def _try_cooldown(db, g, u, command, seconds, now) -> int:
    """Retourne 0 si le délai a été pris, sinon le nombre de secondes restantes."""
    cur = db.execute(
        "INSERT INTO eco_cooldowns (guild_id,user_id,command,available_at) VALUES (?,?,?,?) "
        "ON CONFLICT(guild_id,user_id,command) DO UPDATE SET available_at=excluded.available_at "
        "WHERE eco_cooldowns.available_at<=?", (g, u, command, now + seconds, now))
    if cur.rowcount == 1:
        return 0
    row = db.execute("SELECT available_at FROM eco_cooldowns WHERE guild_id=? AND user_id=? AND command=?",
                     (g, u, command)).fetchone()
    return max(1, int(row[0]) - now)


def _use_cooldown(db, g, u, command, seconds, now) -> None:
    remaining = _try_cooldown(db, g, u, command, seconds, now)
    if remaining:
        raise OnCooldown(remaining)


def cooldown_remaining(db, g, u, command, now=None) -> int:
    row = db.execute("SELECT available_at FROM eco_cooldowns WHERE guild_id=? AND user_id=? AND command=?",
                     (g, u, command)).fetchone()
    return max(0, int(row[0]) - _now(now)) if row else 0


# ══════════════════════════════════════════════════════════════════════════
#  Prison, criminalité
# ══════════════════════════════════════════════════════════════════════════
def jail_release_at(db, g, u, now=None) -> int | None:
    """Heure de libération si le joueur est en prison (table v2 OU table legacy)."""
    now = _now(now)
    row = db.execute("SELECT release_at FROM eco_prison WHERE guild_id=? AND user_id=? AND release_at>?",
                     (g, u, now)).fetchone()
    best = int(row[0]) if row else None
    try:
        legacy = db.execute("SELECT MAX(released_at) FROM prison WHERE guild_id=? AND user_id=? "
                            "AND released=0 AND released_at>?", (g, u, now)).fetchone()
        if legacy and legacy[0]:
            best = max(best or 0, int(legacy[0]))
    except sqlite3.OperationalError:
        pass
    return best


def assert_free(db, g, u, now=None) -> None:
    release = jail_release_at(db, g, u, now)
    if release:
        raise Jailed(release)


def _jail(db, g, u, reason, now, seconds=catalog.PRISON_SECONDS) -> int:
    release = now + seconds
    db.execute(
        "INSERT INTO eco_prison (guild_id,user_id,release_at,reason,jailed_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(guild_id,user_id) DO UPDATE SET release_at=MAX(release_at, excluded.release_at), "
        "reason=excluded.reason, jailed_at=excluded.jailed_at", (g, u, release, reason, now))
    return release


def jail(db, g, u, reason="", now=None, seconds=catalog.PRISON_SECONDS) -> int:
    with transaction(db):
        return _jail(db, g, u, reason, _now(now), seconds)


def crim_get(db, g, u):
    row = db.execute("SELECT value FROM eco_criminality WHERE guild_id=? AND user_id=?", (g, u)).fetchone()
    if row:
        return float(row[0])
    return params.get(db, g, "crim_start")        # None tant que « À définir »


def _crim_change(db, g, u, delta, now) -> None:
    cur = crim_get(db, g, u)
    if cur is None or not delta:
        return
    value = min(100.0, max(0.0, cur + delta))
    db.execute("INSERT INTO eco_criminality (guild_id,user_id,value,updated_at) VALUES (?,?,?,?) "
               "ON CONFLICT(guild_id,user_id) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
               (g, u, value, now))


def _note_illegal(db, g, u, activity, now) -> None:
    db.execute("INSERT INTO eco_illegal_log (guild_id,user_id,activity,created_at) VALUES (?,?,?,?)",
               (g, u, activity, now))
    up = params.get(db, g, "crim_up_illegal")
    if up:
        _crim_change(db, g, u, +up, now)


def _note_legal(db, g, u, now) -> None:
    down = params.get(db, g, "crim_down_legal")
    if down:
        _crim_change(db, g, u, -down, now)


def arrest_probability(db, g, u) -> float:
    """% de risque. RÈGLE CONFIRMÉE : plus la jauge est BASSE, plus le risque est ÉLEVÉ.

    Interpolation linéaire entre `arrest_risk_at_0` et `arrest_risk_at_100`
    (configurables). Tant que non configuré : 0 % (aucune arrestation).
    """
    r0 = params.get(db, g, "arrest_risk_at_0")
    r100 = params.get(db, g, "arrest_risk_at_100")
    crim = crim_get(db, g, u)
    if r0 is None or r100 is None or crim is None:
        return 0.0
    return r0 + (r100 - r0) * (crim / 100.0)


def _maybe_arrest(db, g, u, now, rng, reason) -> bool:
    p = arrest_probability(db, g, u)
    if p > 0 and rng.random() * 100.0 < p:
        _jail(db, g, u, reason, now)
        return True
    return False


# ══════════════════════════════════════════════════════════════════════════
#  Métiers
# ══════════════════════════════════════════════════════════════════════════
def job_of(db, g, u) -> str | None:
    row = db.execute("SELECT job_key FROM eco_user_jobs WHERE guild_id=? AND user_id=?", (g, u)).fetchone()
    return row[0] if row else None


def _require_job(db, g, u, key) -> None:
    if job_of(db, g, u) != key:
        raise WrongJob(key)


def list_jobs(db):
    return db.execute("SELECT * FROM eco_jobs WHERE active=1 ORDER BY price_status DESC, price").fetchall()


def buy_job(db, g, u, job_key, op_id=None, now=None) -> dict:
    now = _now(now)
    with transaction(db):
        claim_op(db, op_id, g, u, "buyjob", now)
        assert_free(db, g, u, now)
        job = db.execute("SELECT * FROM eco_jobs WHERE job_key=? AND active=1", (job_key,)).fetchone()
        if not job:
            raise NotAvailable("Métier inconnu.")
        if job["job_key"] == "papa_noel" and not params.get(db, g, "xmas_enabled"):
            raise NotAvailable("Ce métier saisonnier n'est pas disponible hors événement.")
        if job_of(db, g, u) == job_key:
            raise EconomyError("Tu exerces déjà ce métier.")
        _adjust(db, g, u, job["currency"], -int(job["price"]), "buyjob", job_key, now)
        db.execute("INSERT INTO eco_user_jobs (guild_id,user_id,job_key,purchased_at) VALUES (?,?,?,?) "
                   "ON CONFLICT(guild_id,user_id) DO UPDATE SET job_key=excluded.job_key, "
                   "purchased_at=excluded.purchased_at", (g, u, job_key, now))
        db.execute("UPDATE users SET job=? WHERE guild_id=? AND user_id=?", (job_key, g, u))  # cohérence legacy
        _journal(db, g, u, f"Achat du métier {job_key} ({job['price']} {job['currency']})", now)
    return {"job": job["name"], "price": int(job["price"]), "currency": job["currency"]}


LEGAL_JOBS = {"mineur", "marchand", "banquier", "garde"}


def claim_job(db, g, u, rng=None, now=None) -> dict:
    """Réclame les gains du métier actif ; fréquence propre au métier (persistée)."""
    now, rng = _now(now), rng or random
    with transaction(db):
        assert_free(db, g, u, now)
        key = job_of(db, g, u)
        if not key:
            raise EconomyError("Tu n'as aucun métier actif (`!buyjob`).")
        job = db.execute("SELECT * FROM eco_jobs WHERE job_key=?", (key,)).fetchone()
        if job["claim_interval"] is None or job["claim_min"] is None or job["claim_max"] is None:
            raise NotConfigured([f"claim:{key}"])
        _use_cooldown(db, g, u, f"claim:{key}", int(job["claim_interval"]), now)
        amount = rng.randint(int(job["claim_min"]), int(job["claim_max"]))
        _adjust(db, g, u, ARGENT, amount, "claim", key, now)
        if key in LEGAL_JOBS:
            _note_legal(db, g, u, now)
        else:
            _note_illegal(db, g, u, "claim", now)
        _quest_progress(db, g, u, "claim", 1, now)
    return {"job": key, "amount": amount}


def set_job_claim(db, job_key, interval, claim_min, claim_max) -> None:
    with transaction(db):
        cur = db.execute("UPDATE eco_jobs SET claim_interval=?, claim_min=?, claim_max=? WHERE job_key=?",
                         (interval, claim_min, claim_max, job_key))
        if cur.rowcount != 1:
            raise NotAvailable("Métier inconnu.")


def set_job_price(db, job_key, price, status="confirmé") -> None:
    with transaction(db):
        cur = db.execute("UPDATE eco_jobs SET price=?, price_status=? WHERE job_key=?", (price, status, job_key))
        if cur.rowcount != 1:
            raise NotAvailable("Métier inconnu.")


# ══════════════════════════════════════════════════════════════════════════
#  Activités illégales / pute
# ══════════════════════════════════════════════════════════════════════════
def run_activity(db, g, u, act, rng=None, now=None) -> dict:
    """!trafic / !contrebande (métier requis) : réussite, échec ou arrestation."""
    now, rng = _now(now), rng or random
    job_needed = {"trafic": "trafiquant", "contrebande": "contrebandier"}[act]
    with transaction(db):
        assert_free(db, g, u, now)
        _require_job(db, g, u, job_needed)
        p = params.require(db, g, f"{act}_min", f"{act}_max", f"{act}_success", f"{act}_loss")
        _use_cooldown(db, g, u, act, catalog.SPECIAL_COOLDOWN_SECONDS, now)
        _note_illegal(db, g, u, act, now)
        if rng.random() * 100.0 < p[f"{act}_success"]:
            gain = rng.randint(p[f"{act}_min"], max(p[f"{act}_min"], p[f"{act}_max"]))
            _adjust(db, g, u, ARGENT, gain, act, "succès", now)
            outcome, delta = "success", gain
        else:
            outcome, delta = "fail", 0
            loss = min(p[f"{act}_loss"], balances_unlocked(db, g, u)[ARGENT])
            if loss:
                _adjust(db, g, u, ARGENT, -loss, act, "échec", now)
                delta = -loss
            if _maybe_arrest(db, g, u, now, rng, act):
                outcome = "arrested"
    return {"outcome": outcome, "delta": delta}


def balances_unlocked(db, g, u) -> dict:
    """Soldes sans commit (à utiliser dans une transaction)."""
    _ensure_user(db, g, u)
    row = db.execute("SELECT wallet, bank, frost, flocons FROM users WHERE guild_id=? AND user_id=?", (g, u)).fetchone()
    return {ARGENT: row[0], "bank": row[1], FROST: row[2], FLOCONS: row[3]}


PUTE_EVENTS = {"satisfied": "Le client est satisfait", "unhappy": "Le client n'a pas aimé",
               "police": "La police a débarqué"}


def run_pute(db, g, u, rng=None, now=None) -> dict:
    """Activité fictive non sexuelle : trois événements narratifs aléatoires."""
    now, rng = _now(now), rng or random
    with transaction(db):
        assert_free(db, g, u, now)
        p = params.require(db, g, "pute_p_satisfied", "pute_p_unhappy", "pute_p_police",
                           "pute_gain", "pute_penalty")
        total = p["pute_p_satisfied"] + p["pute_p_unhappy"] + p["pute_p_police"]
        if abs(total - 100.0) > 1e-9:
            raise NotConfigured(["pute_p_* (la somme doit valoir 100)"])
        _use_cooldown(db, g, u, "pute", catalog.SPECIAL_COOLDOWN_SECONDS, now)
        roll = rng.random() * 100.0
        arrested = False
        if roll < p["pute_p_satisfied"]:
            event, delta = "satisfied", p["pute_gain"]
            _adjust(db, g, u, ARGENT, delta, "pute", event, now)
            _note_illegal(db, g, u, "pute", now)
        elif roll < p["pute_p_satisfied"] + p["pute_p_unhappy"]:
            event = "unhappy"
            delta = -min(p["pute_penalty"], balances_unlocked(db, g, u)[ARGENT])
            if delta:
                _adjust(db, g, u, ARGENT, delta, "pute", event, now)
            _note_illegal(db, g, u, "pute", now)
        else:
            event, delta = "police", 0
            _note_illegal(db, g, u, "pute", now)
            arrested = _maybe_arrest(db, g, u, now, rng, "pute")   # selon la jauge et les paramètres
    return {"event": event, "text": PUTE_EVENTS[event], "delta": delta, "arrested": arrested}


def mine(db, g, u, rng=None, now=None) -> dict:
    """!mine : cooldown persisté 1 h ; un Mineur produit plus (multiplicateur configurable)."""
    now, rng = _now(now), rng or random
    with transaction(db):
        assert_free(db, g, u, now)
        _use_cooldown(db, g, u, "mine", 3600, now)
        row = db.execute("SELECT value FROM config WHERE guild_id=? AND key='mine_base'", (g,)).fetchone()
        base = int(row[0]) if row and str(row[0]).isdigit() else 150          # valeur legacy conservée
        mult_row = db.execute("SELECT value FROM config WHERE guild_id=? AND key='admin_mult'", (g,)).fetchone()
        try:
            admin_mult = float(mult_row[0]) if mult_row and mult_row[0] else 1.0
        except ValueError:
            admin_mult = 1.0
        reward = max(15, int(rng.gauss(base, base * 0.5) * admin_mult))
        bonus_active = False
        if job_of(db, g, u) == "mineur":
            m = params.get(db, g, "mine_job_multiplier")
            if m is not None:
                reward = int(reward * m)
                bonus_active = True
        _adjust(db, g, u, ARGENT, reward, "mine", "", now)
        _note_legal(db, g, u, now)
        _quest_progress(db, g, u, "mine", 1, now)
    ore = rng.choice(["cristal de glace", "minerai de lune", "fer polaire", "pierre d'aube", "silex givré"])
    return {"reward": reward, "ore": ore, "miner": job_of(db, g, u) == "mineur", "bonus_active": bonus_active}


# ── Vols (!braquage banque / !rob portefeuille / !hack fictif) ──────────────────
THEFT_TARGET = {"braquage": "bank", "rob": "wallet", "hack": "bank"}


def _shield_active(db, g, u, now) -> bool:
    row = db.execute("SELECT expires_at FROM eco_bank_protection WHERE guild_id=? AND user_id=? AND expires_at>?",
                     (g, u, now)).fetchone()
    return bool(row)


def theft(db, g, thief, victim, mode, rng=None, now=None) -> dict:
    now, rng = _now(now), rng or random
    if mode not in THEFT_TARGET:
        raise EconomyError("Mode de vol inconnu.")
    if thief == victim:
        raise InvalidTarget("Tu ne peux pas te cibler toi-même.")
    column = THEFT_TARGET[mode]
    with transaction(db):
        assert_free(db, g, thief, now)
        if mode == "hack":
            _require_job(db, g, thief, "hacker")
        p = params.require(db, g, f"{mode}_success", f"{mode}_arrest", f"{mode}_pct")
        cap = params.get(db, g, f"{mode}_cap")
        cooldown = params.get(db, g, f"{mode}_cooldown")
        _use_cooldown(db, g, thief, f"{mode}_guard", 3, now)                 # anti-spam technique minimal
        if cooldown:
            _use_cooldown(db, g, thief, mode, cooldown, now)
        if mode == "braquage" and _shield_active(db, g, victim, now):
            raise NotAvailable("La banque de cette cible est protégée par un Banquier.")
        _note_illegal(db, g, thief, mode, now)
        stolen = 0
        if rng.random() * 100.0 < p[f"{mode}_success"]:
            _ensure_user(db, g, victim)
            available = db.execute(f"SELECT {column} FROM users WHERE guild_id=? AND user_id=?", (g, victim)).fetchone()[0]
            stolen = int(math.floor(available * p[f"{mode}_pct"] / 100.0))
            if cap is not None:
                stolen = min(stolen, cap)
            if stolen > 0:
                cur = db.execute(f"UPDATE users SET {column}={column}-? WHERE guild_id=? AND user_id=? AND {column}>=?",
                                 (stolen, g, victim, stolen))
                if cur.rowcount != 1:
                    stolen = 0
            if stolen > 0:
                _tx_log(db, g, victim, mode + "_victime", ARGENT, -stolen, f"par:{thief}", now)
                _adjust(db, g, thief, ARGENT, stolen, mode, f"cible:{victim}", now)
                _journal(db, g, thief, f"Vol réussi ({mode}) : {stolen} Argent", now)
                db.execute("INSERT INTO eco_outbox (guild_id,user_id,kind,payload,created_at) VALUES (?,?,?,?,?)",
                           (g, victim, "theft_victim", json.dumps({"mode": mode, "amount": stolen, "thief": thief}), now))
                return {"outcome": "success", "amount": stolen}
            return {"outcome": "nothing", "amount": 0}
        arrested = False
        if rng.random() * 100.0 < p[f"{mode}_arrest"]:
            arrested = _maybe_arrest(db, g, thief, now, rng, mode)
        return {"outcome": "arrested" if arrested else "fail", "amount": 0}


# ── Garde ──────────────────────────────────────────────────────────────────────
def garde_capture(db, g, garde, rng=None, now=None) -> dict:
    now, rng = _now(now), rng or random
    with transaction(db):
        assert_free(db, g, garde, now)
        _require_job(db, g, garde, "garde")
        p = params.require(db, g, "garde_window_s", "garde_success", "garde_reward")
        _use_cooldown(db, g, garde, "garde", catalog.SPECIAL_COOLDOWN_SECONDS, now)
        _note_legal(db, g, garde, now)
        rows = db.execute(
            "SELECT id, user_id FROM eco_illegal_log WHERE guild_id=? AND handled=0 AND created_at>=? AND user_id<>?",
            (g, now - p["garde_window_s"], garde)).fetchall()
        rows = [r for r in rows if not jail_release_at(db, g, r["user_id"], now)]
        if not rows:
            return {"outcome": "nothing"}
        target = rng.choice(rows)
        if rng.random() * 100.0 < p["garde_success"]:
            db.execute("UPDATE eco_illegal_log SET handled=1 WHERE id=?", (target["id"],))
            release = _jail(db, g, target["user_id"], "capture par un Garde", now)
            _adjust(db, g, garde, ARGENT, p["garde_reward"], "garde", f"capture:{target['user_id']}", now)
            return {"outcome": "captured", "target": target["user_id"], "reward": p["garde_reward"],
                    "release_at": release}
        return {"outcome": "missed", "target": target["user_id"]}


# ── Contrat Assassin (mission fictive neutre) ──────────────────────────────────
def contract_create(db, g, assassin, candidates, rng=None, now=None) -> dict:
    now, rng = _now(now), rng or random
    with transaction(db):
        assert_free(db, g, assassin, now)
        _require_job(db, g, assassin, "assassin")
        p = params.require(db, g, "contrat_deadline_h", "contrat_reward")
        db.execute("UPDATE eco_contracts SET status='expired' WHERE guild_id=? AND assassin_id=? "
                   "AND status='open' AND deadline<=?", (g, assassin, now))
        if db.execute("SELECT 1 FROM eco_contracts WHERE guild_id=? AND assassin_id=? AND status='open'",
                      (g, assassin)).fetchone():
            raise EconomyError("Tu as déjà un contrat en cours.")
        pool = [c for c in candidates if c != assassin]
        if not pool:
            raise InvalidTarget("Aucune cible disponible.")
        _use_cooldown(db, g, assassin, "contrat", catalog.SPECIAL_COOLDOWN_SECONDS, now)
        target = rng.choice(pool)
        deadline = now + int(p["contrat_deadline_h"]) * 3600
        db.execute("INSERT INTO eco_contracts (guild_id,assassin_id,target_id,deadline,created_at) VALUES (?,?,?,?,?)",
                   (g, assassin, target, deadline, now))
    return {"target": target, "deadline": deadline, "reward": p["contrat_reward"]}


def contract_validate(db, g, assassin, now=None) -> dict:
    now = _now(now)
    with transaction(db):
        assert_free(db, g, assassin, now)
        row = db.execute("SELECT * FROM eco_contracts WHERE guild_id=? AND assassin_id=? AND status='open' "
                         "ORDER BY id DESC LIMIT 1", (g, assassin)).fetchone()
        if not row:
            raise NotAvailable("Aucun contrat en cours.")
        if row["deadline"] <= now:
            db.execute("UPDATE eco_contracts SET status='expired' WHERE id=?", (row["id"],))
            return {"status": "expired"}
        reward = params.require(db, g, "contrat_reward")["contrat_reward"]
        cur = db.execute("UPDATE eco_contracts SET status='done' WHERE id=? AND status='open'", (row["id"],))
        if cur.rowcount != 1:
            raise NotAvailable("Contrat déjà traité.")
        _adjust(db, g, assassin, ARGENT, reward, "contrat", f"cible:{row['target_id']}", now)
        _note_illegal(db, g, assassin, "contrat", now)
    return {"status": "done", "reward": reward, "target": row["target_id"]}


# ── Banquier ───────────────────────────────────────────────────────────────────
def bank_protect(db, g, banker, client, now=None) -> dict:
    now = _now(now)
    with transaction(db):
        assert_free(db, g, banker, now)
        _require_job(db, g, banker, "banquier")
        cost = params.get(db, g, "banque_cost") or 0       # non défini → aucun coût
        reward = params.get(db, g, "banque_reward") or 0   # non défini → aucune récompense
        if _shield_active(db, g, client, now):
            raise EconomyError("Cette banque est déjà protégée (pas de cumul).")
        _use_cooldown(db, g, banker, "banque", catalog.SPECIAL_COOLDOWN_SECONDS, now)
        if cost:
            _adjust(db, g, client, ARGENT, -cost, "banque_service", f"banquier:{banker}", now)
        if reward:
            _adjust(db, g, banker, ARGENT, reward, "banque_service", f"client:{client}", now)
        expires = now + catalog.BANK_PROTECTION_SECONDS
        db.execute("INSERT INTO eco_bank_protection (guild_id,user_id,expires_at,banker_id) VALUES (?,?,?,?) "
                   "ON CONFLICT(guild_id,user_id) DO UPDATE SET expires_at=excluded.expires_at, "
                   "banker_id=excluded.banker_id", (g, client, expires, banker))
        _note_legal(db, g, banker, now)
    return {"expires_at": expires, "cost": cost, "reward": reward}


# ══════════════════════════════════════════════════════════════════════════
#  Assurance+, prestige, accidents
# ══════════════════════════════════════════════════════════════════════════
def insurance_active(db, g, u, now=None) -> int | None:
    row = db.execute("SELECT expires_at FROM eco_insurance WHERE guild_id=? AND user_id=? AND expires_at>?",
                     (g, u, _now(now))).fetchone()
    return int(row[0]) if row else None


def buy_insurance_plus(db, g, u, op_id=None, now=None) -> dict:
    now = _now(now)
    with transaction(db):
        claim_op(db, op_id, g, u, "assurance_plus", now)
        price = params.require(db, g, "assurance_plus_price")["assurance_plus_price"]
        if insurance_active(db, g, u, now):
            raise EconomyError("Ton Assurance+ est déjà active (pas de cumul).")
        _adjust(db, g, u, FROST, -price, "assurance_plus", "7j", now)
        expires = now + catalog.INSURANCE_DURATION_SECONDS
        db.execute("INSERT INTO eco_insurance (guild_id,user_id,expires_at) VALUES (?,?,?) "
                   "ON CONFLICT(guild_id,user_id) DO UPDATE SET expires_at=excluded.expires_at", (g, u, expires))
    return {"expires_at": expires, "price": price}


def _charge_expense(db, g, u, amount, category, now, ref="") -> dict:
    """Débite un frais. Assurance+ : 50 % des SEULS frais admissibles ; jamais les objets."""
    if amount <= 0:
        raise EconomyError("Montant invalide.")
    covered = 0
    if category in catalog.INSURABLE_CATEGORIES and insurance_active(db, g, u, now):
        covered = amount * catalog.INSURANCE_SHARE_PERCENT // 100
    paid = amount - covered
    _adjust(db, g, u, ARGENT, -paid, f"frais:{category}", ref or f"total={amount};assurance={covered}", now)
    return {"total": amount, "paid": paid, "covered": covered}


def charge_expense(db, g, u, amount, category, now=None, ref="") -> dict:
    with transaction(db):
        return _charge_expense(db, g, u, amount, category, _now(now), ref)


def prestige_get(db, g, u, now=None) -> float | None:
    now = _now(now)
    row = db.execute("SELECT value,last_update FROM eco_prestige WHERE guild_id=? AND user_id=?", (g, u)).fetchone()
    base = float(row[0]) if row else params.get(db, g, "prestige_start")
    if base is None:
        return None
    last = int(row[1]) if row else now
    decay = params.get(db, g, "prestige_decay_per_hour")
    if decay and now > last:
        factor = 1.0
        if item_qty(db, g, u, catalog.DOG_KEY) > 0:      # Chien Noël : ralentit seulement la baisse
            dog = params.get(db, g, "prestige_dog_factor")
            if dog is not None:
                factor = dog
        base = max(0.0, base - decay * factor * (now - last) / 3600.0)
    return base


def prestige_apply(db, g, u, delta, now=None) -> float | None:
    now = _now(now)
    with transaction(db):
        value = prestige_get(db, g, u, now)
        if value is None:
            return None
        value = min(100.0, max(0.0, value + delta))
        db.execute("INSERT INTO eco_prestige (guild_id,user_id,value,last_update) VALUES (?,?,?,?) "
                   "ON CONFLICT(guild_id,user_id) DO UPDATE SET value=excluded.value, last_update=excluded.last_update",
                   (g, u, value, now))
        return value


def maybe_accident(db, g, u, rng=None, now=None) -> dict | None:
    """Accident aléatoire d'après `accident_rules` (vide tant que non défini)."""
    now, rng = _now(now), rng or random
    rules = params.get(db, g, "accident_rules")
    if not rules:
        return None
    for rule in rules:
        if rng.random() * 100.0 < float(rule["chance"]):
            cost = min(int(rule["cost"]), balances(db, g, u)[ARGENT])
            if cost <= 0:
                return {"name": rule["name"], "total": 0, "paid": 0, "covered": 0}
            with transaction(db):
                res = _charge_expense(db, g, u, cost, rule["category"], now, rule["name"])
            res["name"] = rule["name"]
            return res
    return None


# ══════════════════════════════════════════════════════════════════════════
#  Récompenses, cartes spéciales, BOX, GÂCHA
# ══════════════════════════════════════════════════════════════════════════
def roll_table(table: list[dict], rng) -> dict:
    point = rng.random() * 100.0
    acc = 0.0
    for row in table:
        acc += float(row["weight"])
        if point < acc:
            return row
    return table[-1]


def card_secret() -> bytes:
    return (os.getenv("CARD_SECRET") or os.getenv("DISCORD_TOKEN") or "emilia-frost-dev-secret").encode()


def _card_signature(card_id, g, owner, reward_json) -> str:
    msg = f"{card_id}|{g}|{owner}|{reward_json}".encode()
    return hmac.new(card_secret(), msg, hashlib.sha256).hexdigest()


def _create_card(db, g, owner, reward: dict, now) -> str:
    card_id = uuid.uuid4().hex[:16]
    reward_json = json.dumps(reward, sort_keys=True, ensure_ascii=False)
    sig = _card_signature(card_id, g, owner, reward_json)
    days = params.get(db, g, "card_valid_days")
    expires = now + int(days) * 86400 if days else None
    db.execute("INSERT INTO eco_cards (card_id,guild_id,owner_id,reward,signature,created_at,expires_at) "
               "VALUES (?,?,?,?,?,?,?)", (card_id, g, owner, reward_json, sig, now, expires))
    code = f"{card_id}-{sig[:8]}"
    db.execute("INSERT INTO eco_outbox (guild_id,user_id,kind,payload,created_at) VALUES (?,?,?,?,?)",
               (g, owner, "card_dm", json.dumps({"code": code, "reward": reward, "expires_at": expires}), now))
    return code


def _apply_reward(db, g, u, reward: dict, now, source) -> dict:
    kind = reward["type"]
    if kind in (ARGENT, FROST, FLOCONS):
        _adjust(db, g, u, kind, int(reward["amount"]), source, "récompense", now)
        return {"type": kind, "amount": int(reward["amount"])}
    if kind == "item":
        _add_item(db, g, u, reward["key"], int(reward.get("qty", 1)))
        return {"type": "item", "key": reward["key"]}
    if kind == "random_item":
        pool = []
        if "winnestore" in reward["source"]:
            pool += [i[0] for i in catalog.WINNESTORE_ITEMS]
        if "boutique_noel" in reward["source"]:
            pool += [i[0] for i in catalog.XMAS_ITEMS if i[0] != "carte_speciale"]   # jamais une carte dans une carte
        key = random.choice(pool)
        _add_item(db, g, u, key, 1)
        return {"type": "item", "key": key}
    if kind == "card":
        card_reward = params.require(db, g, "card_default_reward")["card_default_reward"]
        return {"type": "card", "code": _create_card(db, g, u, card_reward, now)}
    raise EconomyError("Récompense inconnue.")


def redeem_card(db, g, u, code, now=None) -> dict:
    now = _now(now)
    try:
        card_id, sig8 = code.strip().split("-", 1)
    except ValueError as exc:
        raise NotAvailable("Code de carte invalide.") from exc
    with transaction(db):
        assert_free(db, g, u, now)
        row = db.execute("SELECT * FROM eco_cards WHERE card_id=? AND guild_id=?", (card_id, g)).fetchone()
        if not row or row["owner_id"] != u or not hmac.compare_digest(row["signature"][:8], sig8):
            raise NotAvailable("Carte introuvable ou non valide pour toi.")
        expected = _card_signature(row["card_id"], g, row["owner_id"], row["reward"])
        if not hmac.compare_digest(expected, row["signature"]):
            raise NotAvailable("Carte falsifiée : authenticité refusée.")
        if row["expires_at"] is not None and row["expires_at"] <= now:
            raise NotAvailable("Cette carte a expiré.")
        cur = db.execute("UPDATE eco_cards SET redeemed_at=? WHERE card_id=? AND redeemed_at IS NULL",
                         (now, card_id))
        if cur.rowcount != 1:
            raise NotAvailable("Cette carte a déjà été utilisée.")
        return _apply_reward(db, g, u, json.loads(row["reward"]), now, "carte_speciale")


def box_table_ready(db, g) -> list[str]:
    """Liste des paramètres manquants pour que les BOX fonctionnent."""
    table = params.get(db, g, "box_table")
    if table is None:
        return ["box_table"]
    if any(r["type"] == "card" for r in table) and params.get(db, g, "card_default_reward") is None:
        return ["card_default_reward"]
    return []


def box_create(db, g, channel_id, now=None) -> int:
    now = _now(now)
    with transaction(db):
        db.execute("UPDATE eco_boxes SET status='expired' WHERE guild_id=? AND status='open'", (g,))
        cur = db.execute("INSERT INTO eco_boxes (guild_id,channel_id,created_at,next_at) VALUES (?,?,?,?)",
                         (g, channel_id, now, now + catalog.BOX_INTERVAL_SECONDS))
        db.execute("UPDATE eco_box_config SET next_at=? WHERE guild_id=?", (now + catalog.BOX_INTERVAL_SECONDS, g))
        return cur.lastrowid


def box_open(db, g, box_id, user, rng=None, now=None, op_id=None) -> dict:
    """Premier clic valide gagne ; la BOX se ferme atomiquement pour tous les autres."""
    now, rng = _now(now), rng or random
    with transaction(db):
        claim_op(db, op_id, g, user, "box_open", now)
        assert_free(db, g, user, now)
        missing = box_table_ready(db, g)
        if missing:
            raise NotConfigured(missing)
        table = params.get(db, g, "box_table")
        reward = roll_table(table, rng)
        cur = db.execute("UPDATE eco_boxes SET status='claimed', opened_by=?, reward=? "
                         "WHERE box_id=? AND guild_id=? AND status='open'",
                         (user, json.dumps(reward), box_id, g))
        if cur.rowcount != 1:
            raise NotAvailable("Cette BOX a déjà été ouverte.")
        return _apply_reward(db, g, user, reward, now, "box")


def papa_gift(db, g, giver, target, rng=None, now=None) -> dict:
    """Petit Papa Noël : une BOX offerte par période de 2 h, au membre choisi."""
    now, rng = _now(now), rng or random
    if giver == target:
        raise InvalidTarget("Choisis un autre membre.")
    with transaction(db):
        assert_free(db, g, giver, now)
        if not params.get(db, g, "xmas_enabled"):
            raise NotAvailable("L'événement de Noël est terminé.")
        _require_job(db, g, giver, "papa_noel")
        missing = box_table_ready(db, g)
        if missing:
            raise NotConfigured(missing)
        _use_cooldown(db, g, giver, "papanoel", catalog.PAPA_INTERVAL_SECONDS, now)
        reward = roll_table(params.get(db, g, "box_table"), rng)
        return _apply_reward(db, g, target, reward, now, "box_papa_noel")


def gacha_pull(db, g, u, payment="frost", rng=None, now=None, op_id=None) -> dict:
    """10 tirages / 2 h / joueur. Coût : 1 Frost ou 2 points de popularité. Jamais d'Argent."""
    now, rng = _now(now), rng or random
    if payment not in ("frost", "popularity"):
        raise EconomyError("Le GÂCHA se paie en Frost ou en popularité (jamais en Argent).")
    with transaction(db):
        claim_op(db, op_id, g, u, "gacha", now)
        assert_free(db, g, u, now)
        if not params.get(db, g, "xmas_enabled"):
            raise NotAvailable("Le GÂCHA de Noël n'est pas actif.")
        table = params.require(db, g, "gacha_table")["gacha_table"]
        row = db.execute("SELECT window_start, pulls_used FROM eco_gacha WHERE guild_id=? AND user_id=?",
                         (g, u)).fetchone()
        if not row or now >= row["window_start"] + catalog.GACHA_WINDOW_SECONDS:
            db.execute("INSERT INTO eco_gacha (guild_id,user_id,window_start,pulls_used) VALUES (?,?,?,0) "
                       "ON CONFLICT(guild_id,user_id) DO UPDATE SET window_start=excluded.window_start, pulls_used=0",
                       (g, u, now))
            window_start, used = now, 0
        else:
            window_start, used = row["window_start"], row["pulls_used"]
        if used >= catalog.GACHA_QUOTA:
            raise QuotaReached(window_start + catalog.GACHA_WINDOW_SECONDS)
        if payment == "frost":
            _adjust(db, g, u, FROST, -1, "gacha", "1 tirage", now)
        else:
            _spend_popularity(db, g, u, catalog.GACHA_POPULARITY_PER_PULL)
        db.execute("UPDATE eco_gacha SET pulls_used=pulls_used+1 WHERE guild_id=? AND user_id=?", (g, u))
        reward = roll_table(table, rng)
        result = _apply_reward(db, g, u, reward, now, "gacha")
    result["remaining"] = catalog.GACHA_QUOTA - used - 1
    result["resets_at"] = window_start + catalog.GACHA_WINDOW_SECONDS
    return result


# ══════════════════════════════════════════════════════════════════════════
#  Popularité
# ══════════════════════════════════════════════════════════════════════════
def _add_popularity(db, g, u, delta) -> None:
    db.execute("INSERT OR IGNORE INTO eco_popularity (guild_id,user_id,points) VALUES (?,?,0)", (g, u))
    if delta < 0:
        db.execute("UPDATE eco_popularity SET points=MAX(0,points+?) WHERE guild_id=? AND user_id=?", (delta, g, u))
    else:
        db.execute("UPDATE eco_popularity SET points=points+? WHERE guild_id=? AND user_id=?", (delta, g, u))


def _spend_popularity(db, g, u, amount) -> None:
    cur = db.execute("UPDATE eco_popularity SET points=points-? WHERE guild_id=? AND user_id=? AND points>=?",
                     (amount, g, u, amount))
    if cur.rowcount != 1:
        raise InsufficientFunds("popularité")


def popularity(db, g, u) -> int:
    row = db.execute("SELECT points FROM eco_popularity WHERE guild_id=? AND user_id=?", (g, u)).fetchone()
    return int(row[0]) if row else 0


def top_popularity(db, g, limit=10):
    return db.execute("SELECT user_id, points FROM eco_popularity WHERE guild_id=? AND points>0 "
                      "ORDER BY points DESC, user_id LIMIT ?", (g, limit)).fetchall()


def pop_give(db, g, giver, target, delta, rng=None, now=None) -> dict:
    """!up (+1) / !down (-1). Garde technique anti-spam ; aucune limite quotidienne inventée."""
    now, rng = _now(now), rng or random
    if giver == target:
        raise InvalidTarget("Tu ne peux pas te cibler toi-même.")
    if delta not in (1, -1):
        raise EconomyError("Valeur invalide.")
    with transaction(db):
        guard = params.get(db, g, "up_cooldown_s") or 10
        _use_cooldown(db, g, giver, f"pop:{'up' if delta > 0 else 'down'}", guard, now)
        _add_popularity(db, g, target, delta)
        bonus = None
        if delta > 0 and params.get(db, g, "xmas_enabled"):
            chance, reward = params.get(db, g, "up_reward_chance"), params.get(db, g, "up_reward")
            if chance and reward and rng.random() * 100.0 < chance:
                bonus = _apply_reward(db, g, giver, reward, now, "up_noel")
    return {"points": popularity(db, g, target), "bonus": bonus}


def popup(db, g, u, rng=None, now=None) -> dict:
    now, rng = _now(now), rng or random
    with transaction(db):
        _use_cooldown(db, g, u, "popup", catalog.POPUP_COOLDOWN_SECONDS, now)
        gain = rng.randint(catalog.POPUP_MIN, catalog.POPUP_MAX)
        _add_popularity(db, g, u, gain)
        bonus = None
        if params.get(db, g, "xmas_enabled"):
            chance, reward = params.get(db, g, "popup_reward_chance"), params.get(db, g, "up_reward")
            if chance and reward and rng.random() * 100.0 < chance:
                bonus = _apply_reward(db, g, u, reward, now, "popup_noel")
    return {"gain": gain, "points": popularity(db, g, u), "bonus": bonus}


# ══════════════════════════════════════════════════════════════════════════
#  WINNESTORE (Frost, rotation 4 h, 4 articles max) et boutique de Noël (Flocons)
# ══════════════════════════════════════════════════════════════════════════
def _slot(now: int) -> int:
    return now - now % catalog.STORE_ROTATION_SECONDS      # grille UTC : stable après redémarrage


def _ensure_rotation(db, g, now, rng) -> sqlite3.Row:
    row = db.execute("SELECT * FROM eco_store_rotation WHERE guild_id=?", (g,)).fetchone()
    if row and now < row["next_at"]:
        return row
    start = _slot(now)
    priced = db.execute("SELECT item_key, cycle_stock FROM eco_items WHERE source='winnestore' AND active=1 "
                        "AND price_frost IS NOT NULL ORDER BY item_key").fetchall()
    chosen = rng.sample(priced, min(catalog.STORE_VISIBLE_MAX, len(priced)))
    db.execute("DELETE FROM eco_store_stock WHERE guild_id=?", (g,))
    for item in chosen:
        db.execute("INSERT INTO eco_store_stock (guild_id,item_key,quantity,visible) VALUES (?,?,?,1)",
                   (g, item["item_key"], item["cycle_stock"]))
    db.execute("INSERT INTO eco_store_rotation (guild_id,rotation_at,next_at) VALUES (?,?,?) "
               "ON CONFLICT(guild_id) DO UPDATE SET rotation_at=excluded.rotation_at, next_at=excluded.next_at",
               (g, start, start + catalog.STORE_ROTATION_SECONDS))
    return db.execute("SELECT * FROM eco_store_rotation WHERE guild_id=?", (g,)).fetchone()


def store_view(db, g, rng=None, now=None) -> dict:
    now, rng = _now(now), rng or random
    with transaction(db):
        rot = _ensure_rotation(db, g, now, rng)
    items = db.execute(
        "SELECT e.item_key, e.name, e.category, e.rarity, e.price_frost, s.quantity FROM eco_store_stock s "
        "JOIN eco_items e ON e.item_key=s.item_key WHERE s.guild_id=? AND s.visible=1 ORDER BY e.name", (g,)).fetchall()
    return {"items": items, "next_at": rot["next_at"]}


def store_buy(db, g, u, item_key, rng=None, now=None, op_id=None) -> dict:
    now, rng = _now(now), rng or random
    with transaction(db):
        claim_op(db, op_id, g, u, "store_buy", now)
        assert_free(db, g, u, now)
        _ensure_rotation(db, g, now, rng)
        stock = db.execute("SELECT * FROM eco_store_stock WHERE guild_id=? AND item_key=? AND visible=1",
                           (g, item_key)).fetchone()
        item = item_info(db, item_key)
        if not stock or not item or item["source"] != "winnestore" or item["price_frost"] is None:
            raise NotAvailable("Cet article n'est pas en vente actuellement.")
        if stock["quantity"] is not None:
            cur = db.execute("UPDATE eco_store_stock SET quantity=quantity-1 WHERE guild_id=? AND item_key=? "
                             "AND visible=1 AND quantity>0", (g, item_key))
            if cur.rowcount != 1:
                raise NotAvailable("Article épuisé pour ce cycle.")
        price = int(item["price_frost"])
        _adjust(db, g, u, FROST, -price, "winnestore", item_key, now)
        _add_item(db, g, u, item_key, 1)
        _quest_progress(db, g, u, "buy", 1, now)
        _journal(db, g, u, f"Achat WINNESTORE {item_key} ({price} Frost)", now)
    return {"name": item["name"], "price": price, "currency": FROST}


def set_store_price(db, item_key, price, stock=None) -> None:
    with transaction(db):
        cur = db.execute("UPDATE eco_items SET price_frost=?, price_status='confirmé', cycle_stock=? "
                         "WHERE item_key=? AND source='winnestore'", (price, stock, item_key))
        if cur.rowcount != 1:
            raise NotAvailable("Article WINNESTORE inconnu.")


def set_xmas_price(db, item_key, price) -> None:
    with transaction(db):
        cur = db.execute("UPDATE eco_items SET price_flocons=?, price_status='confirmé' "
                         "WHERE item_key=? AND source='xmas'", (price, item_key))
        if cur.rowcount != 1:
            raise NotAvailable("Article de Noël inconnu.")


def xmas_buy(db, g, u, item_key, now=None, op_id=None) -> dict:
    now = _now(now)
    with transaction(db):
        claim_op(db, op_id, g, u, "xmas_buy", now)
        assert_free(db, g, u, now)
        if not params.get(db, g, "xmas_enabled"):
            raise NotAvailable("La boutique de Noël est fermée.")
        item = db.execute("SELECT * FROM eco_items WHERE item_key=? AND source='xmas' AND active=1",
                          (item_key,)).fetchone()
        if not item or item["price_flocons"] is None:
            raise NotAvailable("Article de Noël inconnu.")
        owns_dog = item_qty(db, g, u, catalog.DOG_KEY) > 0
        if item_key == catalog.KIBBLE_KEY and not owns_dog:
            raise EconomyError("Les croquettes sont réservées aux propriétaires de Chien Noël.")
        if item_key == catalog.DOG_KEY and owns_dog:
            raise EconomyError("Tu possèdes déjà un Chien Noël (animal exclusif).")
        card_reward = None
        if item_key == catalog.CARD_ITEM_KEY:
            card_reward = params.require(db, g, "card_default_reward")["card_default_reward"]
        price = int(item["price_flocons"])
        _adjust(db, g, u, FLOCONS, -price, "boutique_noel", item_key, now)
        if card_reward is not None:
            _create_card(db, g, u, card_reward, now)
        else:
            _add_item(db, g, u, item_key, 1)
    return {"name": item["name"], "price": price, "currency": FLOCONS}


# ── Marché des joueurs (!trade) ───────────────────────────────────────────────
def listing_create(db, g, seller, item_key, price, qty=1, now=None) -> int:
    now = _now(now)
    if price <= 0 or qty <= 0:
        raise EconomyError("Prix et quantité doivent être positifs.")
    with transaction(db):
        assert_free(db, g, seller, now)
        _require_job(db, g, seller, "marchand")
        if item_qty(db, g, seller, item_key) < qty:
            raise NotAvailable("Tu ne possèdes pas cet objet en quantité suffisante.")
        cur = db.execute("INSERT INTO eco_market_listings (guild_id,seller_id,item_key,quantity,price,created_at) "
                         "VALUES (?,?,?,?,?,?)", (g, seller, item_key, qty, price, now))
        return cur.lastrowid


def listing_buy(db, g, buyer, listing_id, now=None, op_id=None) -> dict:
    now = _now(now)
    with transaction(db):
        claim_op(db, op_id, g, buyer, "listing_buy", now)
        assert_free(db, g, buyer, now)
        row = db.execute("SELECT * FROM eco_market_listings WHERE listing_id=? AND guild_id=?",
                         (listing_id, g)).fetchone()
        if not row or row["status"] != "active":
            raise NotAvailable("Cette annonce n'est plus disponible.")
        if row["seller_id"] == buyer:
            raise InvalidTarget("Tu ne peux pas acheter ta propre annonce.")
        cur = db.execute("UPDATE eco_market_listings SET status='sold', buyer_id=?, closed_at=? "
                         "WHERE listing_id=? AND status='active'", (buyer, now, listing_id))
        if cur.rowcount != 1:
            raise NotAvailable("Cette annonce n'est plus disponible.")
        try:
            _remove_item(db, g, row["seller_id"], row["item_key"], row["quantity"])
        except NotAvailable:
            # le vendeur n'a plus l'objet : on invalide l'annonce hors transaction annulée
            db.rollback()
            with transaction(db):
                db.execute("UPDATE eco_market_listings SET status='invalid', closed_at=? WHERE listing_id=? "
                           "AND status='active'", (now, listing_id))
            raise NotAvailable("Le vendeur ne possède plus cet objet : annonce retirée.")
        _journal(db, g, buyer, f"Vente entre joueurs #{listing_id} ({row['price']} Argent)", now)
        _adjust(db, g, buyer, ARGENT, -row["price"], "trade_achat", f"annonce:{listing_id}", now)
        _adjust(db, g, row["seller_id"], ARGENT, row["price"], "trade_vente", f"annonce:{listing_id}", now)
        _add_item(db, g, buyer, row["item_key"], row["quantity"])
        _quest_progress(db, g, row["seller_id"], "sell", 1, now)
    return {"item": row["item_key"], "price": row["price"], "seller": row["seller_id"]}


def listing_cancel(db, g, seller, listing_id, now=None) -> None:
    """Retrait manuel par le vendeur (règle de retrait non définie par le cahier : vendeur uniquement)."""
    with transaction(db):
        cur = db.execute("UPDATE eco_market_listings SET status='cancelled', closed_at=? WHERE listing_id=? "
                         "AND guild_id=? AND seller_id=? AND status='active'", (_now(now), listing_id, g, seller))
        if cur.rowcount != 1:
            raise NotAvailable("Annonce introuvable ou déjà clôturée.")


def listings(db, g, limit=25):
    return db.execute(
        "SELECT l.*, COALESCE(e.name, l.item_key) AS name FROM eco_market_listings l "
        "LEFT JOIN eco_items e ON e.item_key=l.item_key WHERE l.guild_id=? AND l.status='active' "
        "ORDER BY l.listing_id DESC LIMIT ?", (g, limit)).fetchall()


# ── MARKET du serveur (articles créés par les admins) ─────────────────────────
SERVER_ITEM_KINDS = ("role", "xp", "level", "item", "perk", "access", "service", "argent", "frost", "flocons")


def server_item_add(db, g, name, price, currency, kind, payload="", quantity=None, description="", now=None) -> int:
    if currency not in CURRENCY_COLUMN or kind not in SERVER_ITEM_KINDS or price <= 0:
        raise EconomyError("Article invalide.")
    with transaction(db):
        cur = db.execute("INSERT INTO eco_server_items (guild_id,name,description,price,currency,quantity,kind,payload,"
                         "created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                         (g, name, description, price, currency, quantity, kind, payload, _now(now)))
        return cur.lastrowid


def server_items(db, g):
    return db.execute("SELECT * FROM eco_server_items WHERE guild_id=? AND active=1 ORDER BY id", (g,)).fetchall()


def server_item_remove(db, g, item_id) -> None:
    with transaction(db):
        cur = db.execute("UPDATE eco_server_items SET active=0 WHERE id=? AND guild_id=?", (item_id, g))
        if cur.rowcount != 1:
            raise NotAvailable("Article introuvable.")


def server_item_buy(db, g, u, item_id, now=None, op_id=None) -> dict:
    """Paiement + réservation de stock atomiques ; la livraison Discord se fait ensuite
    (commande `server_item_finalize` ou `server_item_refund` si elle échoue)."""
    now = _now(now)
    with transaction(db):
        claim_op(db, op_id, g, u, "market_buy", now)
        assert_free(db, g, u, now)
        item = db.execute("SELECT * FROM eco_server_items WHERE id=? AND guild_id=? AND active=1", (item_id, g)).fetchone()
        if not item:
            raise NotAvailable("Article introuvable.")
        if item["quantity"] is not None:
            cur = db.execute("UPDATE eco_server_items SET quantity=quantity-1 WHERE id=? AND quantity>0", (item_id,))
            if cur.rowcount != 1:
                raise NotAvailable("Article épuisé.")
        _adjust(db, g, u, item["currency"], -int(item["price"]), "market", f"article:{item_id}", now)
        order_id = uuid.uuid4().hex
        _journal(db, g, u, f"Achat MARKET article #{item_id} ({int(item['price'])} {item['currency']})", now)
        db.execute("INSERT INTO eco_server_orders (order_id,guild_id,user_id,item_id,price,currency,status,created_at) "
                   "VALUES (?,?,?,?,?,?,'pending_delivery',?)",
                   (order_id, g, u, item_id, int(item["price"]), item["currency"], now))
    return {"order_id": order_id, "item": dict(item)}


def server_item_finalize(db, order_id) -> None:
    with transaction(db):
        db.execute("UPDATE eco_server_orders SET status='delivered' WHERE order_id=? AND status='pending_delivery'",
                   (order_id,))


def server_item_refund(db, order_id, reason="", now=None) -> bool:
    """Remboursement atomique d'une commande dont la livraison a échoué."""
    now = _now(now)
    with transaction(db):
        order = db.execute("SELECT * FROM eco_server_orders WHERE order_id=?", (order_id,)).fetchone()
        if not order:
            return False
        cur = db.execute("UPDATE eco_server_orders SET status='refunded' WHERE order_id=? AND status='pending_delivery'",
                         (order_id,))
        if cur.rowcount != 1:
            return False
        _adjust(db, order["guild_id"], order["user_id"], order["currency"], int(order["price"]),
                "market_remboursement", reason[:100], now)
        db.execute("UPDATE eco_server_items SET quantity=quantity+1 WHERE id=? AND quantity IS NOT NULL",
                   (order["item_id"],))
        return True


# ══════════════════════════════════════════════════════════════════════════
#  Quêtes
# ══════════════════════════════════════════════════════════════════════════
QUEST_METRICS = ("claim", "mine", "sell", "buy", "message", "voice", "work", "game")


def quest_template_add(db, g, period, metric, title, target, currency, amount) -> int:
    if period not in ("daily", "weekly") or metric not in QUEST_METRICS or currency not in CURRENCY_COLUMN:
        raise EconomyError("Modèle de quête invalide.")
    with transaction(db):
        cur = db.execute("INSERT INTO eco_quest_templates (guild_id,period,metric,title,target,reward_currency,"
                         "reward_amount) VALUES (?,?,?,?,?,?,?)", (g, period, metric, title, target, currency, amount))
        return cur.lastrowid


def quests_for(db, g, u, period, rng=None, now=None) -> list[sqlite3.Row]:
    """Retourne les quêtes actives ; en attribue de nouvelles si la période est écoulée (3 daily / 4 weekly)."""
    now, rng = _now(now), rng or random
    count, ttl = (3, 86400) if period == "daily" else (4, 7 * 86400)
    with transaction(db):
        db.execute("UPDATE eco_quests SET status='expired' WHERE guild_id=? AND user_id=? AND period=? "
                   "AND status='active' AND expires_at<=?", (g, u, period, now))
        live = db.execute("SELECT 1 FROM eco_quests WHERE guild_id=? AND user_id=? AND period=? AND expires_at>?",
                          (g, u, period, now)).fetchone()
        if not live:
            templates = db.execute("SELECT * FROM eco_quest_templates WHERE guild_id=? AND period=? AND active=1",
                                   (g, period)).fetchall()
            for t in rng.sample(templates, min(count, len(templates))):
                db.execute("INSERT INTO eco_quests (guild_id,user_id,period,template_id,metric,title,target,"
                           "reward_currency,reward_amount,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (g, u, period, t["id"], t["metric"], t["title"], t["target"],
                            t["reward_currency"], t["reward_amount"], now + ttl))
    return db.execute("SELECT * FROM eco_quests WHERE guild_id=? AND user_id=? AND period=? AND expires_at>? "
                      "ORDER BY id", (g, u, period, now)).fetchall()


def _quest_progress(db, g, u, metric, amount, now) -> None:
    """Appelé DANS une transaction : avance les quêtes actives et verse la récompense une seule fois."""
    rows = db.execute("SELECT * FROM eco_quests WHERE guild_id=? AND user_id=? AND metric=? AND status='active' "
                      "AND expires_at>?", (g, u, metric, now)).fetchall()
    for q in rows:
        progress = min(q["target"], q["progress"] + amount)
        if progress >= q["target"]:
            cur = db.execute("UPDATE eco_quests SET progress=?, status='done' WHERE id=? AND status='active'",
                             (progress, q["id"]))
            if cur.rowcount == 1 and q["reward_amount"] > 0:
                _adjust(db, g, u, q["reward_currency"], q["reward_amount"], "quête", q["title"], now)
        else:
            db.execute("UPDATE eco_quests SET progress=? WHERE id=?", (progress, q["id"]))


def quest_progress(db, g, u, metric, amount=1, now=None) -> None:
    with transaction(db):
        _quest_progress(db, g, u, metric, amount, _now(now))


# ══════════════════════════════════════════════════════════════════════════
#  File d'envoi (DM) — reprise sûre après redémarrage
# ══════════════════════════════════════════════════════════════════════════
def outbox_pending(db, limit=25):
    return db.execute("SELECT * FROM eco_outbox WHERE status='pending' AND attempts<5 ORDER BY id LIMIT ?",
                      (limit,)).fetchall()


def outbox_mark(db, row_id, ok: bool) -> None:
    with transaction(db):
        if ok:
            db.execute("UPDATE eco_outbox SET status='sent' WHERE id=?", (row_id,))
        else:
            db.execute("UPDATE eco_outbox SET attempts=attempts+1 WHERE id=?", (row_id,))
