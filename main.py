"""Emilia Frost startup module.

With DISCORD_TOKEN set, run the legacy Emilia bot (whose commands are
registered by emilia_frost.py and emilia_extra.py). If those modules are not
shipped, run the modular cogs bot instead. Without a token, expose a small
health endpoint for deployment diagnostics.
"""
from __future__ import annotations

import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import discord
    from discord.ext import commands
except ImportError:
    discord = None
    commands = None

try:
    from database import Database
except ImportError:
    Database = None


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/health"):
            self.send_error(404, "Not found")
            return
        body = b"Emilia is running\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_health_server() -> None:
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    print(f"Emilia health server listening on port {port}", flush=True)
    server.serve_forever()


if commands is not None:
    class EmiliaBot(commands.Bot):
        def __init__(self, db_path: str | None = None, **kwargs):
            intents = discord.Intents.default()
            intents.message_content = True
            intents.members = True
            owners = {
                int(value.strip())
                for value in os.getenv("OWNER_IDS", "").split(",")
                if value.strip().isdigit()
            }
            super().__init__(
                command_prefix=commands.when_mentioned_or("!", "+", "w."),
                intents=intents,
                help_command=None,
                owner_ids=owners,
                **kwargs,
            )
            self.db = (
                Database(db_path or os.getenv("DATABASE_PATH", "data/emilia_frost.db"))
                if Database is not None else None
            )

        async def initialize_runtime(self):
            if self.db is not None:
                await self.db.initialize()
            for extension in ("cogs.general", "cogs.economy", "cogs.moderation", "cogs.owner"):
                await self.load_extension(extension)

        async def setup_hook(self) -> None:
            await self.initialize_runtime()
            if self.tree is not None:
                await self.tree.sync()
else:
    class EmiliaBot:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("discord.py est nécessaire pour démarrer le bot.")


def _run_modular_bot(token: str) -> None:
    if commands is None:
        raise RuntimeError("discord.py est nécessaire pour démarrer le bot.")
    bot = EmiliaBot()
    bot.run(token)


def main() -> None:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        start_health_server()
        return
        
    threading.Thread(target=start_health_server, daemon=True).start()

    # Restaure la base depuis la dernière sauvegarde en MP (le disque Render est effacé à chaque redémarrage).
    import emilia_backup
    backup_status = emilia_backup.restore(token)

    try:
        import emilia_frost as ef  # noqa: F401
        import emilia_extra
    except ModuleNotFoundError as error:
        if error.name not in {"emilia_frost", "emilia_extra"}:
            raise
        _run_modular_bot(token)
        return

    emilia_backup.apply(ef, backup_status)

    # The patch replaces the help command only after all legacy commands have been registered.
    import emilia_help_patch
    emilia_help_patch.apply(emilia_extra)
    # Économie v2 : REMPLACE les anciennes commandes économiques en conflit (daily, mine, claim membre,
    # solde, payer, alias market/trade) ; les autres modules (tickets, giveaway, modération...) sont intacts.
    import economy_v2
    economy_v2.install(emilia_extra.bot)
    # Quêtes hebdomadaires du staff (points de staff bonus).
    import emilia_quests
    emilia_quests.apply(emilia_extra)
    # Les salons d'entretien de recrutement deviennent de vrais tickets.
    import emilia_ticketfix
    emilia_ticketfix.apply(emilia_extra)
    # Staff+ : absences, évaluation personnalisée, rankup/derank, demandes au-dessus du niveau 10.
    import emilia_staffplus
    emilia_staffplus.apply(emilia_extra)
    # Niveaux des membres : paliers, BOX, salon dédié, carte image (bloqué sans +lvlchannel).
    import emilia_levels
    emilia_levels.apply(emilia_extra)
    # Invitations : journal, valides, usage unique, redémarrages.
    import emilia_invites
    emilia_invites.apply(emilia_extra)
    # WINNERMUSK : catalogue permanent avec ID, prix en Frost.
    import emilia_winner
    emilia_winner.apply(emilia_extra)
    # Prestige : !prestige, !repos, coût des activités.
    import emilia_prestige
    emilia_prestige.apply(emilia_extra)
    emilia_extra.main()


if __name__ == "__main__":
    main()
