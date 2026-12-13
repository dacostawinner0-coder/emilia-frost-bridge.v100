"""Economie Emilia Frost v2 — couche de services atomiques + commandes.

Les modules `schema`, `params`, `catalog` et `service` sont purs (sqlite3 uniquement,
aucune dépendance à discord) afin d'être testables sans connexion Discord.
Le module `cogs` n'est importé que par `setup()`.
"""
from __future__ import annotations

from .schema import init_db, SCHEMA_VERSION  # noqa: F401


def install(bot):
    """Enregistre les commandes économiques v2 sur le bot legacy (remplace les anciennes)."""
    from .cogs import install as _install
    _install(bot)
