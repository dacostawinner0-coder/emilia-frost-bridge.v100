"""Catalogues statiques : métiers, WINNESTORE, boutique de Noël.

Les prix marqués « provisoire » viennent du cahier technique comme *propositions non
validées* : ils sont seulement des valeurs de départ modifiables en base
(`w.jobprice`, `w.xmasprice`). Les prix WINNESTORE en Frost ne sont pas définis dans
le cahier : ils restent à NULL tant que le propriétaire ne les fixe pas
(`w.winneprice`).
"""
from __future__ import annotations

ARGENT, FROST, FLOCONS = "argent", "frost", "flocons"
CURRENCIES = (ARGENT, FROST, FLOCONS)
CURRENCY_COLUMN = {ARGENT: "wallet", FROST: "frost", FLOCONS: "flocons"}
CURRENCY_LABEL = {ARGENT: "⚙️ Argent", FROST: "❄️ Frost", FLOCONS: "❄ Flocons"}

# 650 Argent = 1 Frost (taux fixe, confirmé)
ARGENT_PER_FROST = 650

# (job_key, nom, commande, prix, devise, statut_prix, description)
JOBS = [
    ("mineur", "Mineur", "!mine", 300, FROST, "provisoire",
     "Extrait davantage de minerais avec `!mine`."),
    ("marchand", "Marchand", "!trade", 700, FROST, "provisoire",
     "Met en vente ses objets avec `!trade`."),
    ("garde", "Garde", "!garde", 1200, FROST, "provisoire",
     "Surveille les activités illégales du jeu et tente des captures."),
    ("banquier", "Banquier", "!banque", 1800, FROST, "provisoire",
     "Protège la banque d'un membre pendant 24 h."),
    ("trafiquant", "Trafiquant", "!trafic", 2500, FROST, "provisoire",
     "Activité fictive de trafic de marchandises."),
    ("contrebandier", "Contrebandier", "!contrebande", 3500, FROST, "provisoire",
     "Missions fictives de transport de marchandises."),
    ("assassin", "Assassin", "!contrat", 4600, FROST, "confirmé",
     "Contrats fictifs avec cible et échéance (aucune violence réelle)."),
    ("hacker", "Hacker", "!hack", 6000, FROST, "confirmé",
     "Détournement entièrement fictif dans la base du bot."),
    ("papa_noel", "Petit Papa Noël", "!papanoel", 12000, FLOCONS, "confirmé",
     "Métier saisonnier : offre une BOX à un membre toutes les 2 h."),
]
JOB_KEYS = [j[0] for j in JOBS]

# Articles WINNESTORE (catalogue initial, 21 articles + 1 spécial hors stock).
# (item_key, nom, catégorie, rareté)
WINNESTORE_ITEMS = [
    ("tesla_sparkx", "Tesla SparkX", "Supercars", "Légendaire"),
    ("bugatti_voiture_noire", "Bugatti La Voiture Noire", "Supercars", "Mythique"),
    ("ferrari_250_gto", "Ferrari 250 GTO", "Supercars", "Mythique"),
    ("nissan_skyline_r34", "Nissan Skyline GT-R R34", "Supercars", "Rare"),
    ("porsche_911_gt3_rs", "Porsche 911 GT3 RS", "Supercars", "Rare"),
    ("toyota_corolla", "Toyota Corolla", "Supercars", "Commun"),
    ("vw_golf", "Volkswagen Golf", "Supercars", "Commun"),
    ("peugeot_208", "Peugeot 208", "Supercars", "Commun"),
    ("palais_versailles", "Palais de Versailles", "Maisons", "Mythique"),
    ("villa_leopolda", "Villa Leopolda", "Maisons", "Mythique"),
    ("villa_piscine", "Villa moderne avec piscine à débordement", "Maisons", "Rare"),
    ("chalet_montagne", "Chalet de luxe en montagne", "Maisons", "Rare"),
    ("pavillon_banlieue", "Pavillon de banlieue", "Maisons", "Commun"),
    ("studio", "Appartement studio", "Maisons", "Commun"),
    ("winphone_royal_4x", "Winphone Royal 4x", "Téléphones", "Légendaire"),
    ("iphone_2g", "iPhone 2G (2007 – premier modèle)", "Téléphones", "Mythique"),
    ("vertu_cobra", "Vertu Signature Cobra", "Téléphones", "Mythique"),
    ("iphone_16_pro_max", "iPhone 16 Pro Max (1 To)", "Téléphones", "Rare"),
    ("galaxy_z_fold_6", "Samsung Galaxy Z Fold 6", "Téléphones", "Rare"),
    ("redmi_note_13", "Redmi Note 13", "Téléphones", "Commun"),
    ("galaxy_a15", "Samsung Galaxy A15", "Téléphones", "Commun"),
]
# Légendaire, hors stock normal : obtenu uniquement via une carte spéciale de Noël.
SPECIAL_ITEMS = [
    ("tesla_cybernetique", "Tesla Cybernétique", "Supercars", "Légendaire"),
]

STORE_VISIBLE_MAX = 4
STORE_ROTATION_SECONDS = 4 * 3600

# Boutique de Noël : (item_key, nom, prix Flocons, statut_prix, notes)
XMAS_ITEMS = [
    ("role_perso", "Rôle personnalisé", 300, "provisoire", "Bon à échanger auprès du staff."),
    ("enfant_noel", "Enfant Noël", 500, "provisoire", ""),
    ("traineau_noel", "Traîneau de Noël", 1800, "provisoire", ""),
    ("supercar_noel", "Supercar de Noël", 3500, "provisoire", ""),
    ("noelxphone", "NoëlXPhone", 2500, "provisoire", ""),
    ("chateau_noel", "Château Noël", 7000, "provisoire", ""),
    ("carte_speciale", "Carte spéciale", 9000, "provisoire",
     "Génère une carte spéciale à usage unique envoyée en DM."),
    ("chien_noel", "Chien Noël", 12000, "confirmé",
     "Animal exclusif et rare ; ralentit la baisse du Prestige."),
    ("croquettes_chien", "Croquettes Chien Noël", 200, "provisoire",
     "Réservées aux propriétaires de Chien Noël."),
]
XMAS_KEYS = [x[0] for x in XMAS_ITEMS]
DOG_KEY = "chien_noel"
KIBBLE_KEY = "croquettes_chien"
CARD_ITEM_KEY = "carte_speciale"

# Frais admissibles à l'Assurance+ (catégories explicites, jamais « tout »).
INSURABLE_CATEGORIES = frozenset({"repair", "accident_fee", "unexpected_fee"})
INSURANCE_SHARE_PERCENT = 50
INSURANCE_DURATION_SECONDS = 7 * 86400

# Délais fixes confirmés
SPECIAL_COOLDOWN_SECONDS = 5 * 3600      # commandes spéciales
PRISON_SECONDS = 2 * 3600
BANK_PROTECTION_SECONDS = 24 * 3600
BOX_INTERVAL_SECONDS = 2 * 3600
PAPA_INTERVAL_SECONDS = 2 * 3600
GACHA_QUOTA = 10
GACHA_WINDOW_SECONDS = 2 * 3600
GACHA_POPULARITY_PER_PULL = 2
POPUP_COOLDOWN_SECONDS = 12 * 3600
POPUP_MIN, POPUP_MAX = 1, 12
