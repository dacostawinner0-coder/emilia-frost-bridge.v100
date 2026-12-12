"""Sauvegarde automatique de la base SQLite en message privé au propriétaire.

Sur le plan gratuit de Render, le disque est effacé à chaque redémarrage.
  restore(token)    au démarrage, AVANT d'importer le bot : si la base n'existe
                    pas, récupère la dernière sauvegarde dans les MP du
                    propriétaire (API REST Discord).
  apply(ef, statut) après l'import du bot : toutes les 5 minutes, envoie la base
                    compressée en MP (silencieux), seulement si elle a changé.
                    Les 5 dernières sauvegardes sont conservées.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import time
import urllib.request

import discord
from discord.ext import tasks

API = "https://discord.com/api/v10"
PREFIX = "emilia_backup_"
SUFFIX = ".db.gz"
KEEP = 5
MAX_BYTES = 9 * 1024 * 1024
USER_AGENT = "DiscordBot (emilia-frost-backup, 1.0)"

_state = {"last_hash": None}


def _owner_id() -> int:
    raw = (os.getenv("OWNER_ID") or os.getenv("WINNER_ID") or "").strip()
    return int(raw) if raw.isdigit() else 0


def _db_path() -> str:
    return os.getenv("DATABASE_PATH", "database/bot.db")


def _api(method: str, path: str, token: str, body=None):
    headers = {"Authorization": f"Bot {token}", "User-Agent": USER_AGENT}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def _download(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def _install(raw: bytes, path: str) -> None:
    if not raw.startswith(b"SQLite format 3\x00"):
        raise ValueError("fichier reçu : ce n'est pas une base SQLite")
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".db", dir=folder)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        check = sqlite3.connect(tmp)
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            check.close()
        if result != "ok":
            raise ValueError(f"base corrompue ({result})")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def restore(token: str) -> str:
    """Renvoie 'present', 'restored', 'none' ou 'error'. Ne lève jamais."""
    path = _db_path()
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return "present"
    owner = _owner_id()
    if not owner:
        print("backup: OWNER_ID manquant, restauration impossible.", flush=True)
        return "error"
    try:
        channel = _api("POST", "/users/@me/channels", token, {"recipient_id": str(owner)})
        messages = _api("GET", f"/channels/{channel['id']}/messages?limit=100", token)
        for message in messages:
            if not message.get("author", {}).get("bot"):
                continue
            for attachment in message.get("attachments", []):
                name = attachment.get("filename", "")
                if name.startswith(PREFIX) and name.endswith(SUFFIX):
                    raw = gzip.decompress(_download(attachment["url"]))
                    _install(raw, path)
                    print(f"backup: base restaurée depuis {name}", flush=True)
                    return "restored"
        print("backup: aucune sauvegarde trouvée (premier démarrage ?).", flush=True)
        return "none"
    except Exception as ex:
        print(f"backup: restauration impossible ({type(ex).__name__}: {ex})", flush=True)
        return "error"


def _snapshot_gz(path: str) -> bytes:
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        source = sqlite3.connect(path)
        target = sqlite3.connect(tmp)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        with open(tmp, "rb") as handle:
            raw = handle.read()
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return gzip.compress(raw, 9, mtime=0)


async def _backup_once(bot: discord.Client, owner_id: int) -> None:
    path = _db_path()
    if not os.path.exists(path):
        return
    blob = await asyncio.to_thread(_snapshot_gz, path)
    digest = hashlib.sha256(blob).hexdigest()
    if digest == _state["last_hash"]:
        return
    if len(blob) > MAX_BYTES:
        print(f"backup: base trop grosse pour Discord ({len(blob) // 1024} Ko).", flush=True)
        return
    user = bot.get_user(owner_id) or await bot.fetch_user(owner_id)
    name = f"{PREFIX}{time.strftime('%Y%m%d_%H%M%S', time.gmtime())}{SUFFIX}"
    message = await user.send(
        content=f"💾 Sauvegarde automatique — {len(blob) // 1024} Ko",
        file=discord.File(io.BytesIO(blob), filename=name),
        silent=True,
    )
    _state["last_hash"] = digest
    kept = 0
    async for old in message.channel.history(limit=100):
        if (old.author.id == bot.user.id and old.attachments
                and old.attachments[0].filename.startswith(PREFIX)):
            kept += 1
            if kept > KEEP:
                try:
                    await old.delete()
                except discord.HTTPException:
                    pass


def apply(ef, status: str) -> None:
    if status == "error":
        print("backup: restauration ratée, sauvegardes désactivées pour cette session.", flush=True)
        return
    owner_id = _owner_id()
    if not owner_id:
        print("backup: OWNER_ID manquant, sauvegardes désactivées.", flush=True)
        return
    bot = ef.bot

    @tasks.loop(minutes=5)
    async def backup_loop():
        try:
            await _backup_once(bot, owner_id)
        except discord.Forbidden:
            print("backup: impossible d'écrire en MP (MP fermés ?).", flush=True)
        except Exception as ex:
            print(f"backup: {type(ex).__name__}: {ex}", flush=True)

    @backup_loop.before_loop
    async def _before_backup():
        await bot.wait_until_ready()

    @bot.listen("on_ready")
    async def _start_backup_loop():
        if not backup_loop.is_running():
            backup_loop.start()
