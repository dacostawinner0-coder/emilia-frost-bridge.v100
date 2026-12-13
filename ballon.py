"""Ballon d'Or mensuel (cahier §10.2) — machine à états pilotée par l'heure UTC, idempotente.

Chronologie : annonce de 8 candidats 5 jours avant le début du mois (sans classement ni valeurs) ->
vote de 24 h le 1er -> 5 finalistes parmi les 8 -> résultats 3 jours après la clôture (journal).
Les cinq finalistes reçoivent une BOX ; les trois non sélectionnés aussi, après la cérémonie.

Choix d'implémentation (cahier muet, donc *documentés et modifiables*) :
  * Top 8 : on parcourt à tour de rôle les classements Popularité, Argent, Messages, Vocal, Niveau et on
    prend le meilleur candidat pas encore retenu (un membre présent dans plusieurs classements compte une fois).
  * Départage : on compare les cinq statistiques (somme des rangs, plus petit = mieux). Si l'égalité persiste
    à la frontière 5e/6e place, l'événement passe en `needs_decision` et le propriétaire tranche (`resolve`).
  * Les distinctions (Ballon d'Or, Meilleur jeune, Top donateur…) n'ont AUCUNE règle de calcul dans le cahier :
    elles sont attribuées par le propriétaire (`award`) ; seule la règle d'unicité des trophées individuels est imposée.
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timezone

from . import params, service as s
from .catalog import ARGENT

CANDIDATES = 8
FINALISTS = 5
ANNOUNCE_DAYS_BEFORE = 5
RESULTS_DELAY = 3 * 86400
DISTINCTIONS = ("Ballon d'Or", "Meilleur jeune", "Top donateur", "Meilleure famille")   # + « Finaliste » dérivé
EXCLUSIVE = ("Ballon d'Or", "Meilleur jeune")                    # un seul trophée individuel par membre
RANKINGS = ("popularity", "argent", "messages", "voice", "level")


def month_key(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m")


def month_start(ts: int) -> int:
    d = datetime.fromtimestamp(ts, timezone.utc)
    return int(datetime(d.year, d.month, 1, tzinfo=timezone.utc).timestamp())


def next_month_start(ts: int) -> int:
    d = datetime.fromtimestamp(ts, timezone.utc)
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp())


# ── Activité mensuelle ────────────────────────────────────────────────────────────
def track_activity(db, g, u, *, messages=0, voice_minutes=0, now=None) -> None:
    month = month_key(s._now(now))
    with s.transaction(db):
        db.execute("INSERT INTO eco_activity (guild_id,user_id,month,messages,voice_minutes) VALUES (?,?,?,?,?) "
                   "ON CONFLICT(guild_id,user_id,month) DO UPDATE SET messages=messages+excluded.messages, "
                   "voice_minutes=voice_minutes+excluded.voice_minutes", (g, u, month, messages, voice_minutes))


def rankings(db, g, month: str) -> dict[str, list[int]]:
    out = {
        "popularity": [r[0] for r in db.execute(
            "SELECT user_id FROM eco_popularity WHERE guild_id=? AND points>0 ORDER BY points DESC, user_id", (g,))],
        "argent": [r[0] for r in db.execute(
            "SELECT user_id FROM users WHERE guild_id=? AND wallet+bank>0 ORDER BY wallet+bank DESC, user_id", (g,))],
        "messages": [r[0] for r in db.execute(
            "SELECT user_id FROM eco_activity WHERE guild_id=? AND month=? AND messages>0 ORDER BY messages DESC, user_id",
            (g, month))],
        "voice": [r[0] for r in db.execute(
            "SELECT user_id FROM eco_activity WHERE guild_id=? AND month=? AND voice_minutes>0 "
            "ORDER BY voice_minutes DESC, user_id", (g, month))],
        "level": [r[0] for r in db.execute(
            "SELECT user_id FROM users WHERE guild_id=? AND level>1 ORDER BY level DESC, xp DESC, user_id", (g,))],
    }
    return out


def select_top8(ranks: dict[str, list[int]], exclude=()) -> list[int]:
    chosen: list[int] = []
    pointers = {k: 0 for k in RANKINGS}
    while len(chosen) < CANDIDATES:
        progressed = False
        for key in RANKINGS:
            lst = ranks[key]
            while pointers[key] < len(lst) and (lst[pointers[key]] in chosen or lst[pointers[key]] in exclude):
                pointers[key] += 1
            if pointers[key] < len(lst):
                chosen.append(lst[pointers[key]])
                pointers[key] += 1
                progressed = True
                if len(chosen) == CANDIDATES:
                    break
        if not progressed:
            break
    return chosen


def rank_score(ranks: dict[str, list[int]], uid: int) -> int:
    total = 0
    for key in RANKINGS:
        lst = ranks[key]
        total += lst.index(uid) + 1 if uid in lst else len(lst) + 1
    return total


# ── Cycle de vie ────────────────────────────────────────────────────────────────
def configure(db, g, channel_id, finalist_role_id=None) -> None:
    with s.transaction(db):
        db.execute("INSERT INTO eco_ballon_config (guild_id,channel_id,finalist_role_id) VALUES (?,?,?) "
                   "ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, "
                   "finalist_role_id=COALESCE(excluded.finalist_role_id, finalist_role_id)",
                   (g, channel_id, finalist_role_id))


def ensure_event(db, g, now=None):
    """Crée l'événement du mois prochain dès l'annonce (J-5). Retourne la ligne ou None."""
    now = s._now(now)
    if not db.execute("SELECT 1 FROM eco_ballon_config WHERE guild_id=?", (g,)).fetchone():
        return None
    first = next_month_start(now)
    announce_at = first - ANNOUNCE_DAYS_BEFORE * 86400
    if now < announce_at:
        return None
    month = month_key(first)
    with s.transaction(db):
        row = db.execute("SELECT * FROM eco_ballon_events WHERE guild_id=? AND month=?", (g, month)).fetchone()
        if row:
            return None
        ranks = rankings(db, g, month_key(now))
        picks = select_top8(ranks)
        if len(picks) < FINALISTS + 1:       # trop peu de membres actifs : pas d'événement ce mois-ci
            return None
        vote_end = first + int(params.get(db, g, "ballon_vote_hours")) * 3600
        cur = db.execute("INSERT INTO eco_ballon_events (guild_id,month,announce_at,vote_start,vote_end,results_at,created_at) "
                         "VALUES (?,?,?,?,?,?,?)", (g, month, announce_at, first, vote_end, vote_end + RESULTS_DELAY, now))
        eid = cur.lastrowid
        for uid in picks:
            stats = {k: (ranks[k].index(uid) + 1 if uid in ranks[k] else None) for k in RANKINGS}
            db.execute("INSERT INTO eco_ballon_candidates (event_id,user_id,stats) VALUES (?,?,?)", (eid, uid, json.dumps(stats)))
    return db.execute("SELECT * FROM eco_ballon_events WHERE event_id=?", (eid,)).fetchone()


def event(db, event_id):
    return db.execute("SELECT * FROM eco_ballon_events WHERE event_id=?", (event_id,)).fetchone()


def candidates(db, event_id) -> list[int]:
    return [r[0] for r in db.execute("SELECT user_id FROM eco_ballon_candidates WHERE event_id=? ORDER BY user_id", (event_id,))]


def vote(db, g, event_id, voter, picks: list[int], now=None) -> int:
    now = s._now(now)
    picks = list(dict.fromkeys(picks))
    with s.transaction(db):
        ev = db.execute("SELECT * FROM eco_ballon_events WHERE event_id=? AND guild_id=?", (event_id, g)).fetchone()
        if not ev or not (ev["vote_start"] <= now < ev["vote_end"]) or ev["stage"] not in ("announced", "voting"):
            raise s.NotAvailable("Le vote n'est pas ouvert.")
        if not picks:
            raise s.EconomyError("Choisis au moins un candidat.")
        if len(picks) > FINALISTS:
            raise s.EconomyError(f"Tu peux choisir {FINALISTS} candidats au maximum.")
        valid = set(candidates(db, event_id))
        if any(p not in valid for p in picks):
            raise s.InvalidTarget("Candidat invalide.")
        if voter in picks:
            raise s.InvalidTarget("Tu ne peux pas voter pour toi-même.")   # garde anti-abus (non prévue par le cahier)
        db.execute("DELETE FROM eco_ballon_votes WHERE event_id=? AND voter_id=?", (event_id, voter))
        for p in picks:
            db.execute("INSERT INTO eco_ballon_votes (event_id,voter_id,candidate_id,created_at) VALUES (?,?,?,?)",
                       (event_id, voter, p, now))
    return len(picks)


def tally(db, event_id) -> dict[int, int]:
    counts = {c: 0 for c in candidates(db, event_id)}
    for r in db.execute("SELECT candidate_id, COUNT(*) FROM eco_ballon_votes WHERE event_id=? GROUP BY candidate_id", (event_id,)):
        counts[r[0]] = r[1]
    return counts


def _order(db, ev) -> list[tuple[int, int, int]]:
    ranks = rankings(db, ev["guild_id"], month_key(ev["announce_at"]))
    counts = tally(db, ev["event_id"])
    rows = [(uid, counts[uid], rank_score(ranks, uid)) for uid in counts]
    return sorted(rows, key=lambda r: (-r[1], r[2]))


def close_vote(db, event_id, now=None) -> dict:
    """Détermine les finalistes. Égalité persistante à la frontière => `needs_decision`."""
    now = s._now(now)
    with s.transaction(db):
        ev = event(db, event_id)
        if ev["stage"] not in ("announced", "voting"):
            return {"stage": ev["stage"]}
        rows = _order(db, ev)
        cut_votes, cut_score = rows[FINALISTS - 1][1], rows[FINALISTS - 1][2]
        nxt = rows[FINALISTS] if len(rows) > FINALISTS else None
        if nxt and (nxt[1], nxt[2]) == (cut_votes, cut_score):
            tied = [r[0] for r in rows if (r[1], r[2]) == (cut_votes, cut_score)]
            db.execute("UPDATE eco_ballon_events SET stage='needs_decision' WHERE event_id=?", (event_id,))
            return {"stage": "needs_decision", "tied": tied}
        _set_finalists(db, ev, [r[0] for r in rows[:FINALISTS]])
    return {"stage": "closed", "finalists": [r[0] for r in rows[:FINALISTS]]}


def resolve(db, event_id, finalists: list[int]) -> None:
    """Décision du propriétaire quand l'égalité persiste."""
    with s.transaction(db):
        ev = event(db, event_id)
        if ev["stage"] != "needs_decision":
            raise s.NotAvailable("Aucune décision en attente.")
        valid = set(candidates(db, event_id))
        if len(set(finalists)) != FINALISTS or any(f not in valid for f in finalists):
            raise s.EconomyError(f"Indique exactement {FINALISTS} finalistes parmi les candidats.")
        _set_finalists(db, ev, list(dict.fromkeys(finalists)))


def _set_finalists(db, ev, finalists: list[int]) -> None:
    eid = ev["event_id"]
    db.execute("UPDATE eco_ballon_candidates SET finalist=0 WHERE event_id=?", (eid,))
    for uid in finalists:
        db.execute("UPDATE eco_ballon_candidates SET finalist=1 WHERE event_id=? AND user_id=?", (eid, uid))
        db.execute("INSERT OR IGNORE INTO eco_ballon_rewards (event_id,user_id,kind) VALUES (?,?,'finalist_box')", (eid, uid))
    for uid in candidates(db, eid):
        if uid not in finalists:
            db.execute("INSERT OR IGNORE INTO eco_ballon_rewards (event_id,user_id,kind) VALUES (?,?,'ceremony_box')", (eid, uid))
    db.execute("UPDATE eco_ballon_events SET stage='closed' WHERE event_id=?", (eid,))
    cfg = db.execute("SELECT finalist_role_id FROM eco_ballon_config WHERE guild_id=?", (ev["guild_id"],)).fetchone()
    if cfg and cfg[0]:
        for uid in finalists:
            db.execute("INSERT OR IGNORE INTO eco_ballon_roles (guild_id,user_id,role_id,event_id) VALUES (?,?,?,?)",
                       (ev["guild_id"], uid, cfg[0], eid))


def finalists(db, event_id) -> list[int]:
    return [r[0] for r in db.execute("SELECT user_id FROM eco_ballon_candidates WHERE event_id=? AND finalist=1 ORDER BY user_id", (event_id,))]


def roles_for_member(db, g, u) -> list[int]:
    """Rôles de finaliste à restaurer si le membre revient sur le serveur (sans recréer de rôle)."""
    latest = db.execute("SELECT MAX(event_id) FROM eco_ballon_roles WHERE guild_id=?", (g,)).fetchone()[0]
    if latest is None:
        return []
    return [r[0] for r in db.execute("SELECT role_id FROM eco_ballon_roles WHERE guild_id=? AND user_id=? AND event_id=?", (g, u, latest))]


# ── Distinctions ───────────────────────────────────────────────────────────────────
def award(db, event_id, distinction, user_id=None, family_id=None, now=None) -> None:
    if distinction not in DISTINCTIONS:
        raise s.EconomyError("Distinction inconnue : " + ", ".join(DISTINCTIONS))
    with s.transaction(db):
        ev = event(db, event_id)
        if not ev:
            raise s.NotAvailable("Événement inconnu.")
        if distinction == "Meilleure famille":
            if family_id is None:
                raise s.EconomyError("Indique la famille.")
        else:
            if user_id is None:
                raise s.EconomyError("Indique le membre.")
            if distinction in EXCLUSIVE:
                clash = db.execute(
                    "SELECT distinction FROM eco_ballon_awards WHERE event_id=? AND user_id=? AND distinction IN (%s) AND distinction<>?"
                    % ",".join("?" * len(EXCLUSIVE)), (event_id, user_id, *EXCLUSIVE, distinction)).fetchone()
                if clash:
                    raise s.EconomyError(f"Ce membre a déjà un trophée individuel ({clash[0]}).")
        db.execute("INSERT INTO eco_ballon_awards (event_id,distinction,user_id,family_id,created_at) VALUES (?,?,?,?,?) "
                   "ON CONFLICT(event_id,distinction) DO UPDATE SET user_id=excluded.user_id, family_id=excluded.family_id",
                   (event_id, distinction, user_id, family_id, s._now(now)))


def awards(db, event_id):
    return db.execute("SELECT * FROM eco_ballon_awards WHERE event_id=?", (event_id,)).fetchall()


def publish_results(db, event_id, now=None) -> dict:
    """Passe en 'results'. « Finaliste » est dérivé (voir `finalist_distinction`), pas stocké."""
    with s.transaction(db):
        ev = event(db, event_id)
        if ev["stage"] != "closed":
            raise s.NotAvailable("Résultats non publiables dans cet état.")
        db.execute("UPDATE eco_ballon_events SET stage='results' WHERE event_id=?", (event_id,))
    return {"finalists": finalists(db, event_id), "finalist_distinction": finalist_distinction(db, event_id),
            "awards": [dict(a) for a in awards(db, event_id)]}


def finalist_distinction(db, event_id) -> list[int]:
    """Finalistes SANS autre trophée individuel (règle : un seul trophée individuel par membre)."""
    taken = {r[0] for r in db.execute(
        "SELECT user_id FROM eco_ballon_awards WHERE event_id=? AND distinction IN (?,?) AND user_id IS NOT NULL",
        (event_id, "Ballon d'Or", "Meilleur jeune"))}
    return [u for u in finalists(db, event_id) if u not in taken]


def pending_rewards(db, g, now=None):
    now = s._now(now)
    return db.execute(
        "SELECT r.* FROM eco_ballon_rewards r JOIN eco_ballon_events e ON e.event_id=r.event_id "
        "WHERE e.guild_id=? AND r.status='pending' AND (r.kind='finalist_box' OR (r.kind='ceremony_box' AND e.stage='results'))",
        (g,)).fetchall()


def deliver_rewards(db, g, rng=None, now=None) -> list[dict]:
    """Remet les BOX (même table que les BOX ordinaires). Reste en attente tant que `box_table` n'est pas configurée."""
    now, rng = s._now(now), rng or random
    if s.box_table_ready(db, g):
        return []
    done = []
    with s.transaction(db):
        for r in pending_rewards(db, g, now):
            cur = db.execute("UPDATE eco_ballon_rewards SET status='done' WHERE event_id=? AND user_id=? AND kind=? AND status='pending'",
                             (r["event_id"], r["user_id"], r["kind"]))
            if cur.rowcount != 1:
                continue
            reward = s.roll_table(params.get(db, g, "box_table"), rng)
            result = s._apply_reward(db, g, r["user_id"], reward, now, "ballon_or")
            done.append({"user_id": r["user_id"], "kind": r["kind"], "result": result})
    return done


def owner_summary(db, event_id) -> dict:
    """Résumé pour le propriétaire : distinctions et difficultés, SANS nom de gagnant ni de serveur."""
    ev = event(db, event_id)
    return {"month": ev["month"], "stage": ev["stage"], "candidates": len(candidates(db, event_id)),
            "votes_cast": db.execute("SELECT COUNT(DISTINCT voter_id) FROM eco_ballon_votes WHERE event_id=?", (event_id,)).fetchone()[0],
            "awarded": [a["distinction"] for a in awards(db, event_id)],
            "missing_awards": [d for d in DISTINCTIONS if d not in {a["distinction"] for a in awards(db, event_id)}],
            "difficulties": ["égalité persistante : décision requise"] if ev["stage"] == "needs_decision" else []}


def advance(db, g, now=None) -> list[tuple[str, int]]:
    """Fait avancer les événements du serveur selon l'heure ; renvoie les actions à publier (type, event_id)."""
    now = s._now(now)
    actions: list[tuple[str, int]] = []
    created = ensure_event(db, g, now)
    if created:
        actions.append(("announce", created["event_id"]))
    for ev in db.execute("SELECT * FROM eco_ballon_events WHERE guild_id=? AND stage IN ('announced','voting','closed')", (g,)).fetchall():
        if ev["stage"] == "announced" and now >= ev["vote_start"]:
            with s.transaction(db):
                db.execute("UPDATE eco_ballon_events SET stage='voting' WHERE event_id=? AND stage='announced'", (ev["event_id"],))
            actions.append(("vote_open", ev["event_id"]))
            ev = event(db, ev["event_id"])
        if ev["stage"] in ("announced", "voting") and now >= ev["vote_end"]:
            res = close_vote(db, ev["event_id"], now)
            actions.append(("needs_decision" if res["stage"] == "needs_decision" else "vote_closed", ev["event_id"]))
            ev = event(db, ev["event_id"])
        if ev["stage"] == "closed" and now >= ev["results_at"]:
            publish_results(db, ev["event_id"], now)
            actions.append(("results", ev["event_id"]))
    return actions
