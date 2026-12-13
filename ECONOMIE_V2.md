# Économie v2 — rapport de livraison

Branche `feature/economie-v2`, d'après le cahier technique « Refonte complète du système économique et des événements de Noël » (v1.0, 3 déc. 2026).

> **Statut honnête :** tout ce qui est décrit ci-dessous est *développé et testé localement* (tests automatisés, SQLite). **Rien n'a été testé sur un vrai serveur Discord ni après un redéploiement Render.** Vérifier avec les logs Render avant de considérer la fonctionnalité comme validée.

## Ce qui a été remplacé (et non empilé)

| Ancien | Nouveau |
|---|---|
| `!daily` (récompense + série) et `/daily` | `!daily` = 3 quêtes / 24 h (cahier §9.2) ; le slash `/daily` est retiré |
| `!mine` | `!mine` atomique, cooldown persisté, bonus Mineur (multiplicateur configurable) |
| `!claim` membre n'existait pas ; `+claim` = ticket | **Une seule commande** `claim` : `!claim` = gains du métier, `+claim` = ticket (comportement inchangé) |
| `!solde` / `!balance` | Affiche Argent, Frost, Flocons, métier, popularité, criminalité, prestige, Assurance+, prison |
| `!payer` / `!pay` (non atomique) | Transfert SQL atomique, idempotent, autorisé en prison, multi-monnaies |
| alias `market` de `!marche`, alias `trade` de `!echange` | Retirés : `!market` = boutique du serveur, `!trade` = marché des joueurs (cahier). `!marche` et `!echange` existent toujours |
| `bank_interest_loop` | Retirée : doublon sans garde qui versait 0,5 % à chaque redémarrage en plus de `interest_loop` |
| `/help` (NameError sur `ef`) | Corrigé (`import emilia_frost as ef`) ; catégorie « 💰 Économie » désormais visible |

Non touchés : welcome/goodbye, modération, tickets, giveaways, bumpworld, staff, WINNERMUSK, familles, enchères, assurances legacy, etc. `cogs/economy.py` reste du code mort en production (utilisé seulement si les modules legacy sont absents).

## Architecture

- `economy_v2/schema.py` : migrations versionnées (`eco_schema`), sauvegarde `backups/` avant migration, ajout des colonnes `users.frost` et `users.flocons` (`CHECK >= 0`). **Argent = `users.wallet` existant** : aucun solde n'est migré ni modifié.
- `economy_v2/service.py` : toute la logique, sans dépendance à Discord. Transactions `BEGIN IMMEDIATE`, débits conditionnels (`... AND solde >= ?`), idempotence par `op_id`, journal `eco_tx` (+ miroir dans l'ancienne table `transactions`).
- `economy_v2/params.py` : paramètres « À définir » **sans valeur par défaut inventée**. Une commande dont un paramètre manque répond « paramètre non configuré » et ne consomme ni cooldown ni solde.
- `economy_v2/catalog.py` : métiers, 22 articles WINNESTORE (21 + Tesla Cybernétique hors stock), boutique de Noël.
- `economy_v2/cogs.py` : commandes, panneaux (boutons/menus/modals liés à l'auteur, expiration 120 s), tâches (BOX, DM, classement, vocal).

## Règles du cahier appliquées

Conversion 650 Argent = 1 Frost sans frais, reçu et historique · un seul métier, achat à chaque changement, cooldown 5 h conservé · prison 2 h persistée (table v2 **et** table legacy `prison`), activités bloquées, transferts autorisés · jauge de criminalité : **plus elle est basse, plus le risque d'arrestation est élevé** (règle non inversée) · Assurance+ : 7 jours, 50 % des seuls frais d'une catégorie admissible · WINNESTORE : Frost uniquement, 4 articles max, rotation 4 h persistante, dernier exemplaire sans double vente · BOX collective : premier clic valide gagne · Petit Papa Noël : 1 BOX / 2 h · GÂCHA : 10 tirages / 2 h / joueur, Frost ou 2 pts de popularité, jamais d'Argent · cartes : usage unique, signées (HMAC), liées au propriétaire, expiration optionnelle, DM via file d'envoi · MARKET : paiement + stock atomiques, remboursement si la livraison échoue · quêtes : 3 quotidiennes / 4 hebdomadaires.

## Paramètres qui nécessitent encore une décision (`w.ecoparams` les liste)

Prix définitifs de Mineur, Marchand, Garde, Banquier, Trafiquant, Contrebandier (valeurs du cahier = *provisoires*, modifiables par `w.jobprice`) · fréquence et gains de `!claim` par métier (`w.jobclaim`) · **prix en Frost des articles WINNESTORE** (le cahier n'en donne aucun : la boutique reste vide tant que `w.winneprice` n'est pas utilisé) · prix de Noël autres que Chien Noël (`w.xmasprice`) · table de drop GÂCHA et BOX (somme = 100 % exigée) · récompense de la carte spéciale · gains/probabilités de `!trafic`, `!contrebande`, `!pute`, `!rob`, `!braquage`, `!hack`, `!garde` · jauge de criminalité (départ, hausse, baisse, risque d'arrestation à 0 et à 100) · Banquier (coût, récompense) · Prestige (départ, baisse, repos, facteur Chien Noël) et accidents · Assurance+ (prix) · nom définitif de la commande de validation des contrats (`!contratvalider` provisoire).

## Ce qui n'est PAS fait (à ne pas considérer comme livré)

- **Non testés sur un vrai Discord** : familles (`!family …`), Ballon d'Or (annonce J-5, vote, clôture, résultats, rôles finalistes), mini-jeux (`!pileouface !des !pfc !nombre !quiz !blackjack !slots`) et envoi du journal privé. La logique métier est testée (SQLite) et les 7 mini-jeux sont exécutés avec un contexte simulé ; les boucles `ballon_loop`, `dues_loop` et les boutons/menus de vote n'ont été vérifiés qu'à la lecture et à la syntaxe. À essayer sur un serveur de test avant la production.
- **Hypothèses que j'ai dû faire (le cahier ne tranche pas)** : Top 8 = tourniquet sur les 5 classements (popularité, argent, messages, vocal, niveau) · égalité de vote départagée par la somme des rangs, égalité persistante à la 5ᵉ place → décision du propriétaire (`w.ballonresolve`) · pas de vote pour soi-même · « Finaliste » dérivé (finaliste sans autre trophée individuel) · Ballon d'Or, Meilleur jeune, Top donateur attribués manuellement par le propriétaire (`w.ballonaward`) faute de règle de calcul · cotisation de 126 Argent prélevée par famille sur sa caisse (la caisse peut devenir négative = dette) à l'intervalle `family_dues_interval_s` · « Meilleure famille » selon `best_family_metric` (balance|members|popularity).
- Les anciennes familles sont **copiées** (une fois) vers les tables v2 ; les tables legacy ne sont pas modifiées. Les anciennes boucles `family_upkeep_loop` et `war_loop` sont désactivées ; `!guerre`, `!ballonor`, `!roulette`, `!courses` sont retirés ; `!pileouface`, `!des`, `!blackjack` sont remplacés par des versions sans mise.
- Nouveaux paramètres à fixer : `family_dues_interval_s` (puis `w.famdues`), `best_family_metric`, `game_reward` (récompense fixe, ex. `{"type":"argent","amount":10}`), `game_cooldown_s`. Sans `game_reward`, les mini-jeux ne versent rien. `ballon_vote_hours` vaut 24 par défaut.
- **Prestige** : jauge, baisse naturelle et effet du Chien Noël calculés, mais pas de commande de repos ni de conséquences « du lendemain » (règles non définies). Les accidents ne se déclenchent que si `accident_rules` est configuré.
- **Journal privé** : envoyé dans le salon `log_admin_id` (configuré via `+setlogadmin`) ; sans ce salon, les messages restent en file d'attente.
- Expiration des Flocons / objets de Noël après l'événement : aucune suppression automatique (règle non définie, volontairement).
- Les vues de panneaux (conversion, WINNESTORE…) ne sont pas persistantes après redémarrage (elles expirent proprement) ; seul le bouton de BOX l'est.
- Anciennes tâches legacy (`auto_tax_loop`, etc.) non auditées ligne à ligne pour leur reprise après redémarrage.

## Tests

`pytest tests --ignore=tests/test_database.py --ignore=tests/test_startup.py` → voir le résultat dans la description de la PR. Les deux fichiers ignorés échouaient **déjà avant ces changements** (`from database import Database` : le paquet `database/` masque `database.py`).
