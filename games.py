"""Mini-jeux SANS mise (cahier §9.3) : logique pure + enregistrement des résultats.

Aucune mise d'Argent, aucune cagnotte : la récompense d'une victoire est FIXE (`game_reward`,
« À définir » => jeu sans récompense) et indépendante de toute mise. Participants : 1 à 4 (humains et/ou bots).
Les bots sont représentés par l'identifiant 0 et ne reçoivent jamais de récompense.
"""
from __future__ import annotations

import json
import random
import uuid

from . import params, service as s

MAX_PLAYERS = 4
BOT = 0
LOCK_TTL = 300                      # garde technique : un joueur ne peut pas être dans deux parties à la fois
TECH_REWARD_COOLDOWN = 30           # garde technique si `game_cooldown_s` n'est pas défini

SLOT_SYMBOLS = ["❄️", "💎", "🔮", "⭐", "🍀"]
RPS = ("pierre", "feuille", "ciseaux")
BEATS = {"pierre": "ciseaux", "feuille": "pierre", "ciseaux": "feuille"}

QUIZ = [
    ("Quelle est la capitale de la France ?", ["Lyon", "Paris", "Marseille", "Lille"], 1),
    ("Combien font 7 × 8 ?", ["54", "56", "64", "48"], 1),
    ("Quelle planète est surnommée la planète rouge ?", ["Vénus", "Jupiter", "Mars", "Mercure"], 2),
    ("Quel est le plus grand océan du monde ?", ["Atlantique", "Indien", "Arctique", "Pacifique"], 3),
    ("Combien de continents compte-t-on classiquement ?", ["5", "6", "7", "8"], 2),
    ("Quel gaz les plantes absorbent-elles pour la photosynthèse ?", ["Oxygène", "Dioxyde de carbone", "Azote", "Hélium"], 1),
    ("Qui a peint la Joconde ?", ["Michel-Ange", "Raphaël", "Léonard de Vinci", "Monet"], 2),
    ("Quel est le plus grand mammifère terrestre ?", ["Girafe", "Éléphant d'Afrique", "Rhinocéros", "Hippopotame"], 1),
    ("Combien y a-t-il de minutes dans une heure et demie ?", ["60", "75", "90", "100"], 2),
    ("Quel est le symbole chimique de l'eau ?", ["CO2", "H2O", "O2", "NaCl"], 1),
    ("Dans quel pays se trouve la ville de Kyoto ?", ["Chine", "Corée du Sud", "Japon", "Thaïlande"], 2),
    ("Quelle est la couleur obtenue en mélangeant bleu et jaune ?", ["Vert", "Orange", "Violet", "Marron"], 0),
]


# ── Logique pure ─────────────────────────────────────────────────────────────────
def coin(picks: dict[int, str], rng) -> tuple[str, list[int]]:
    result = rng.choice(["pile", "face"])
    return result, [u for u, p in picks.items() if p == result]


def dice(players: list[int], rng) -> tuple[dict[int, int], list[int]]:
    rolls = {u: rng.randint(1, 6) + rng.randint(1, 6) for u in players}
    top = max(rolls.values())
    return rolls, [u for u, r in rolls.items() if r == top]


def rps(picks: dict[int, str]) -> list[int]:
    """Gagnants : détenteurs du choix qui bat tous les autres choix présents ; nul si 1 ou 3 choix distincts."""
    kinds = set(picks.values())
    if len(kinds) != 2:
        return []
    a, b = sorted(kinds)
    win = a if BEATS[a] == b else b
    return [u for u, p in picks.items() if p == win]


def guess(guesses: dict[int, int], rng, secret: int | None = None) -> tuple[int, list[int]]:
    secret = secret or rng.randint(1, 100)
    if not guesses:
        return secret, []
    best = min(abs(v - secret) for v in guesses.values())
    return secret, [u for u, v in guesses.items() if abs(v - secret) == best]


def card_value(rank: int) -> int:
    return 11 if rank == 1 else min(rank, 10)


def hand_value(cards: list[int]) -> int:
    total = sum(card_value(c) for c in cards)
    aces = sum(1 for c in cards if c == 1)
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total


def new_deck(rng) -> list[int]:
    deck = [r for r in range(1, 14) for _ in range(4)]
    rng.shuffle(deck)
    return deck


def dealer_play(dealer: list[int], deck: list[int]) -> list[int]:
    while hand_value(dealer) < 17:
        dealer.append(deck.pop())
    return dealer


def blackjack_winners(hands: dict[int, list[int]], dealer: list[int]) -> list[int]:
    dv = hand_value(dealer)
    out = []
    for u, h in hands.items():
        v = hand_value(h)
        if v <= 21 and (dv > 21 or v > dv):
            out.append(u)
    return out


def slots(rng) -> tuple[list[str], bool]:
    reels = [rng.choice(SLOT_SYMBOLS) for _ in range(3)]
    return reels, len(set(reels)) == 1


def quiz_question(rng) -> dict:
    q, options, answer = rng.choice(QUIZ)
    order = list(range(len(options)))
    rng.shuffle(order)
    return {"question": q, "options": [options[i] for i in order], "answer": order.index(answer)}


# ── Parties : verrou anti-double participation, historique, récompense fixe ───────────
def start(db, g, humans: list[int], game: str, now=None) -> str:
    """Réserve les joueurs pour une partie. Lève si l'un d'eux joue déjà."""
    now = s._now(now)
    if not 1 <= len(humans) <= MAX_PLAYERS:
        raise s.EconomyError(f"Une partie accepte 1 à {MAX_PLAYERS} participants.")
    game_id = uuid.uuid4().hex
    with s.transaction(db):
        db.execute("DELETE FROM eco_game_lock WHERE expires_at<=?", (now,))
        for u in humans:
            if db.execute("SELECT 1 FROM eco_game_lock WHERE guild_id=? AND user_id=?", (g, u)).fetchone():
                raise s.EconomyError("Un participant est déjà dans une partie en cours.")
        for u in humans:
            db.execute("INSERT INTO eco_game_lock (guild_id,user_id,game_id,expires_at) VALUES (?,?,?,?)",
                       (g, u, game_id, now + LOCK_TTL))
    return game_id


def release(db, game_id) -> None:
    with s.transaction(db):
        db.execute("DELETE FROM eco_game_lock WHERE game_id=?", (game_id,))


def finish(db, g, game_id, game, participants: list[int], winners: list[int], now=None) -> dict:
    """Enregistre le résultat (une seule fois) et verse la récompense FIXE aux gagnants humains éligibles."""
    now = s._now(now)
    paid: list[int] = []
    reward = None
    with s.transaction(db):
        try:
            db.execute("INSERT INTO eco_game_history (game_id,guild_id,game,participants,winners,created_at) VALUES (?,?,?,?,?,?)",
                       (game_id, g, game, json.dumps(participants), json.dumps(winners), now))
        except Exception:                      # clé dupliquée : résultat déjà enregistré, rien n'est versé deux fois
            return {"paid": [], "reward": None, "duplicate": True}
        db.execute("DELETE FROM eco_game_lock WHERE game_id=?", (game_id,))
        cfg = params.get(db, g, "game_reward")
        if cfg:
            reward = cfg
            cooldown = params.get(db, g, "game_cooldown_s") or TECH_REWARD_COOLDOWN
            for u in dict.fromkeys(winners):
                if u == BOT:
                    continue
                if s._try_cooldown(db, g, u, "game_reward", cooldown, now) == 0:
                    s._adjust(db, g, u, cfg["type"], int(cfg["amount"]), "mini_jeu", game, now)
                    s._quest_progress(db, g, u, "game", 1, now)
                    paid.append(u)
    return {"paid": paid, "reward": reward, "duplicate": False}
