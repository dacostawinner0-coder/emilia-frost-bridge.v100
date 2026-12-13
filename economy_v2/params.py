"""Paramètres configurables de l'économie.

Règle du cahier : *ne jamais inventer* un taux, un prix ou une probabilité non validé.
Tout ce qui est « À définir » a pour défaut `None` : la commande concernée répond alors
« paramètre non configuré » au lieu d'utiliser une valeur arbitraire. Le propriétaire les
fixe avec `w.ecoset <clé> <valeur>` (par serveur) ; `w.ecoparams` liste ce qui manque.

Types : int, float, pct (0-100), json (validé par un validateur dédié), bool.
"""
from __future__ import annotations

import json
import sqlite3

# clé -> (type, défaut, description, validé_par_le_cahier)
DEFS: dict[str, tuple[str, object, str, bool]] = {}


def _d(key, typ, default, desc, confirmed=False):
    DEFS[key] = (typ, default, desc, confirmed)


# ── Événement / général ───────────────────────────────────────────────────────
_d("xmas_enabled", "bool", True, "Événement de Noël actif (boutique, GÂCHA, Papa Noël).", True)
_d("crim_start", "float", None, "Jauge de criminalité initiale d'un joueur (0-100).")
_d("crim_down_legal", "float", None, "Baisse de la jauge par activité légale.")
_d("crim_up_illegal", "float", None, "Hausse de la jauge par activité illégale.")
_d("arrest_risk_at_0", "pct", None, "Risque d'arrestation (%) quand la jauge vaut 0 (plus bas = plus de risque).")
_d("arrest_risk_at_100", "pct", None, "Risque d'arrestation (%) quand la jauge vaut 100.")
_d("garde_window_s", "int", None, "Fenêtre (s) pendant laquelle une activité illégale peut être capturée par un Garde.")
_d("garde_success", "pct", None, "Chance de réussite d'une capture par un Garde (%).")
_d("garde_reward", "int", None, "Récompense en Argent d'une capture réussie.")

# ── Activités illégales / pute : <act>_{min,max,success,arrest} ──────────────
for _act, _label in (("trafic", "Trafiquant"), ("contrebande", "Contrebandier"),
                     ("pute", "!pute")):
    _d(f"{_act}_min", "int", None, f"{_label} : gain minimum (Argent).")
    _d(f"{_act}_max", "int", None, f"{_label} : gain maximum (Argent).")
    _d(f"{_act}_success", "pct", None, f"{_label} : probabilité de réussite (%).")
    _d(f"{_act}_loss", "int", None, f"{_label} : perte en cas d'échec (Argent, 0 = aucune).")
_d("pute_p_satisfied", "pct", None, "!pute : probabilité de « Le client est satisfait » (%).")
_d("pute_p_unhappy", "pct", None, "!pute : probabilité de « Le client n'a pas aimé » (%).")
_d("pute_p_police", "pct", None, "!pute : probabilité de « La police a débarqué » (%). La somme des trois doit valoir 100.")
_d("pute_gain", "int", None, "!pute : gain si le client est satisfait (Argent).")
_d("pute_penalty", "int", None, "!pute : perte si le client n'a pas aimé (Argent).")

# ── Vols ─────────────────────────────────────────────────────────────────────
for _act, _label in (("braquage", "!braquage (banque)"), ("rob", "!rob (portefeuille)"),
                     ("hack", "!hack (fictif)")):
    _d(f"{_act}_success", "pct", None, f"{_label} : probabilité de réussite (%).")
    _d(f"{_act}_arrest", "pct", None, f"{_label} : probabilité d'arrestation parmi les échecs (%).")
    _d(f"{_act}_pct", "pct", None, f"{_label} : part volée du solde visé (%).")
    _d(f"{_act}_cap", "int", None, f"{_label} : montant maximal volable.")
    _d(f"{_act}_cooldown", "int", None, f"{_label} : délai (s) entre deux tentatives.")
    _d(f"{_act}_victim_shield", "int", None, f"{_label} : durée (s) de protection de la victime après un vol réussi (aucune si vide).")

# ── Contrat Assassin / Banquier ───────────────────────────────────────────────
_d("contrat_deadline_h", "int", None, "Assassin : durée d'un contrat (heures).")
_d("contrat_reward", "int", None, "Assassin : récompense (Argent) si la mission est validée avant l'échéance.")
_d("banque_cost", "int", None, "Banquier : coût (Argent) payé par le client pour la protection de 24 h.")
_d("banque_reward", "int", None, "Banquier : récompense (Argent) versée au Banquier par protection.")

# ── Prestige / accidents ───────────────────────────────────────────────────────
_d("prestige_start", "float", None, "Prestige initial (0-100).")
_d("prestige_decay_per_hour", "float", None, "Baisse naturelle du Prestige par heure.")
_d("prestige_rest_per_hour", "float", None, "Récupération du Prestige par heure de repos.")
_d("prestige_dog_factor", "float", None, "Facteur appliqué à la baisse pour un propriétaire de Chien Noël (0-1, ex. 0.5).")
_d("accident_rules", "json", None, "Liste JSON d'accidents : [{\"name\":..,\"chance\":pct,\"cost\":int,\"category\":\"repair\"}].")
_d("assurance_plus_price", "int", None, "Prix de l'Assurance+ (Frost, 7 jours).")

# ── BOX / GÂCHA / cartes ──────────────────────────────────────────────────────
_d("box_table", "json", None, "Récompenses des BOX : [{\"type\":\"argent|frost|flocons|card\",\"amount\":int,\"weight\":pct}] (somme = 100).")
_d("gacha_table", "json", None, "Récompenses GÂCHA : [{\"type\":\"flocons|item\",\"amount\":int|\"key\":str,\"weight\":pct}] (somme = 100).")
_d("card_default_reward", "json", None, "Récompense de la carte spéciale achetée à la boutique de Noël : {\"type\":\"item\",\"key\":\"...\"} ou {\"type\":\"random_item\",\"source\":[\"winnestore\",\"boutique_noel\"]}.")
_d("card_valid_days", "int", None, "Durée de validité (jours) des cartes spéciales ; vide = illimitée.")

# ── Popularité ────────────────────────────────────────────────────────────────
_d("up_reward_chance", "pct", None, "Noël : chance qu'un !up déclenche une récompense (%).")
_d("up_reward", "json", None, "Récompense d'un !up / !popup pendant Noël : {\"type\":\"flocons\",\"amount\":int}.")
_d("popup_reward_chance", "pct", None, "Noël : chance qu'un !popup déclenche une récompense (%).")
_d("up_cooldown_s", "int", None, "Délai (s) entre deux !up par membre (anti-farm) ; vide = garde technique de 10 s seulement.")

# ── Familles / Ballon d'Or / mini-jeux ─────────────────────────────────────────
_d("family_max_members", "int", None, "Nombre maximal de membres par famille (vide = illimité).")
_d("family_dues_interval_s", "int", None, "Intervalle (s) de la cotisation fixe de 126 Argent prélevée sur la caisse (vide = aucune cotisation).")
_d("best_family_metric", "str", None, "Critère « Meilleure famille » : balance | members | popularity.")
_d("ballon_vote_hours", "int", 24, "Durée du vote du Ballon d'Or (heures).", True)
_d("game_reward", "json", None, "Récompense FIXE d'une victoire en mini-jeu : {\"type\":\"argent|frost|flocons\",\"amount\":int} (aucune mise).")
_d("game_cooldown_s", "int", None, "Délai (s) entre deux victoires récompensées par joueur (anti-farm) ; vide = 30 s technique.")

# ── Marché des joueurs ────────────────────────────────────────────────────────
_d("mine_job_multiplier", "float", None, "Multiplicateur de gains de !mine pour un Mineur.")


class ParamError(ValueError):
    pass


def _validate_table(raw: object, kinds: set[str]) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise ParamError("La table doit être une liste JSON non vide.")
    total = 0.0
    for row in raw:
        if not isinstance(row, dict) or row.get("type") not in kinds:
            raise ParamError(f"Chaque ligne doit avoir un « type » parmi {sorted(kinds)}.")
        w = row.get("weight")
        if not isinstance(w, (int, float)) or isinstance(w, bool) or w <= 0:
            raise ParamError("Chaque ligne doit avoir un « weight » (%) strictement positif.")
        if row["type"] in ("argent", "frost", "flocons"):
            a = row.get("amount")
            if not isinstance(a, int) or isinstance(a, bool) or a <= 0:
                raise ParamError("Une récompense monétaire exige un « amount » entier > 0.")
        elif row["type"] == "item" and not isinstance(row.get("key"), str):
            raise ParamError("Une récompense « item » exige une « key ».")
        total += float(w)
    if abs(total - 100.0) > 1e-9:
        raise ParamError(f"La somme des probabilités doit valoir exactement 100 % (actuellement {total:g}).")
    return raw


def parse_value(key: str, raw: str):
    if key not in DEFS:
        raise ParamError(f"Paramètre inconnu : {key}")
    typ = DEFS[key][0]
    text = raw.strip()
    if text.lower() in ("none", "null", "vide", "-", ""):
        return None
    try:
        if typ == "int":
            v = int(text)
            if v < 0:
                raise ParamError("Valeur négative interdite.")
            return v
        if typ == "float":
            v = float(text.replace(",", "."))
            if v < 0:
                raise ParamError("Valeur négative interdite.")
            return v
        if typ == "pct":
            v = float(text.replace(",", ".").rstrip("%"))
            if not 0 <= v <= 100:
                raise ParamError("Un pourcentage doit être compris entre 0 et 100.")
            return v
        if typ == "bool":
            if text.lower() in ("1", "true", "oui", "on", "yes"):
                return True
            if text.lower() in ("0", "false", "non", "off", "no"):
                return False
            raise ParamError("Booléen attendu (oui/non).")
        if typ == "str":
            if key == "best_family_metric" and text not in ("balance", "members", "popularity"):
                raise ParamError("Valeurs : balance, members, popularity.")
            return text
        if typ == "json":
            value = json.loads(text)
            return _validate_json(key, value)
    except json.JSONDecodeError as exc:
        raise ParamError(f"JSON invalide : {exc.msg}") from exc
    except ValueError as exc:
        if isinstance(exc, ParamError):
            raise
        raise ParamError("Valeur invalide.") from exc
    raise ParamError("Type non géré.")


def _validate_json(key: str, value):
    if key == "box_table":
        return _validate_table(value, {"argent", "frost", "flocons", "card"})
    if key == "gacha_table":
        return _validate_table(value, {"flocons", "item"})
    if key == "card_default_reward":
        if not isinstance(value, dict) or value.get("type") not in ("item", "random_item", "argent", "frost", "flocons"):
            raise ParamError("Récompense de carte invalide.")
        if value["type"] == "random_item":
            src = value.get("source")
            if not isinstance(src, list) or not src or not set(src) <= {"winnestore", "boutique_noel"}:
                raise ParamError("« source » doit être une liste parmi « winnestore » et « boutique_noel ».")
        return value
    if key == "game_reward":
        if not isinstance(value, dict) or value.get("type") not in ("argent", "frost", "flocons"):
            raise ParamError("Récompense invalide.")
        if not isinstance(value.get("amount"), int) or value["amount"] <= 0:
            raise ParamError("« amount » entier > 0 requis.")
        return value
    if key == "up_reward":
        if not isinstance(value, dict) or value.get("type") not in ("argent", "frost", "flocons"):
            raise ParamError("Récompense invalide.")
        if not isinstance(value.get("amount"), int) or value["amount"] <= 0:
            raise ParamError("« amount » entier > 0 requis.")
        return value
    if key == "accident_rules":
        if not isinstance(value, list):
            raise ParamError("Liste JSON attendue.")
        for r in value:
            if not isinstance(r, dict) or not {"name", "chance", "cost", "category"} <= set(r):
                raise ParamError("Chaque accident exige name, chance, cost, category.")
        return value
    return value


def get(db: sqlite3.Connection, guild_id: int, key: str):
    typ, default, _desc, _c = DEFS[key]
    row = db.execute("SELECT value FROM eco_params WHERE guild_id=? AND key=?", (guild_id, key)).fetchone()
    if row is None or row[0] is None:
        return default
    stored = row[0]
    if typ == "json":
        return json.loads(stored)
    if typ == "int":
        return int(stored)
    if typ in ("float", "pct"):
        return float(stored)
    if typ == "bool":
        return stored == "1"
    return stored        # str


def set_(db: sqlite3.Connection, guild_id: int, key: str, value) -> None:
    typ = DEFS[key][0]
    if value is None:
        db.execute("DELETE FROM eco_params WHERE guild_id=? AND key=?", (guild_id, key))
    else:
        if typ == "json":
            stored = json.dumps(value, ensure_ascii=False)
        elif typ == "bool":
            stored = "1" if value else "0"
        else:
            stored = str(value)
        db.execute(
            "INSERT INTO eco_params (guild_id,key,value) VALUES (?,?,?) "
            "ON CONFLICT(guild_id,key) DO UPDATE SET value=excluded.value", (guild_id, key, stored))
    db.commit()


def missing(db: sqlite3.Connection, guild_id: int) -> list[str]:
    return [k for k, (_t, default, _d2, _c) in DEFS.items()
            if default is None and get(db, guild_id, k) is None]


def require(db: sqlite3.Connection, guild_id: int, *keys: str) -> dict:
    """Retourne les valeurs ou lève NotConfigured avec la liste des clés manquantes."""
    values, absent = {}, []
    for k in keys:
        v = get(db, guild_id, k)
        if v is None:
            absent.append(k)
        values[k] = v
    if absent:
        raise NotConfigured(absent)
    return values


class NotConfigured(Exception):
    def __init__(self, keys: list[str]):
        self.keys = keys
        super().__init__("Paramètres non configurés : " + ", ".join(keys))
