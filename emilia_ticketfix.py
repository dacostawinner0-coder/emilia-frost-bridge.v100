"""Les salons d'entretien de recrutement (recrut-…) deviennent de vrais tickets.

Le bouton « Tester » crée le salon mais ne l'enregistrait pas dans la table
`tickets` : +claim, +ticketnote, +ticketadd, !close… répondaient « ce salon n'est
pas un ticket ». Ce module corrige sans toucher à emilia_staff.py :

  • avant toute commande lancée dans un salon d'entretien (candidature « testing » ou
    « accepted »), il enregistre le salon comme ticket (catégorie « recrutement »,
    pris en charge par le testeur) ;
  • quand un salon est supprimé, son ticket est marqué comme fermé.
"""
from __future__ import annotations

import time


def apply(extra) -> None:
    est = extra.est
    bot = est.bot
    connect = est.connect

    def register(db, guild_id: int, channel_id: int) -> None:
        app = db.execute(
            "SELECT user_id, tester_id, status FROM recruit_applications "
            "WHERE guild_id=? AND ticket_channel_id=?", (guild_id, channel_id)).fetchone()
        if app is None or app["status"] not in ("testing", "accepted"):
            return
        known = db.execute("SELECT 1 FROM tickets WHERE guild_id=? AND channel_id=?",
                           (guild_id, channel_id)).fetchone()
        if known:
            return
        tester = app["tester_id"]
        db.execute(
            "INSERT INTO tickets (guild_id, channel_id, user_id, staff_id, category, status, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (guild_id, channel_id, app["user_id"], tester, "recrutement",
             "claimed" if tester else "open", int(time.time())))
        db.commit()

    @bot.check
    async def _register_recruit_ticket(ctx):
        if ctx.guild is not None and getattr(ctx, "channel", None) is not None:
            try:
                db = connect()
                try:
                    est.init_staff_db(db)
                    register(db, ctx.guild.id, ctx.channel.id)
                finally:
                    db.close()
            except Exception as ex:
                print(f"ticketfix: {type(ex).__name__}: {ex}", flush=True)
        return True

    @bot.listen("on_guild_channel_delete")
    async def _close_ticket_of_deleted_channel(channel):
        try:
            db = connect()
            try:
                db.execute("UPDATE tickets SET status='closed', closed_at=? "
                           "WHERE guild_id=? AND channel_id=? AND status IN ('open','claimed')",
                           (int(time.time()), channel.guild.id, channel.id))
                db.commit()
            finally:
                db.close()
        except Exception as ex:
            print(f"ticketfix: {type(ex).__name__}: {ex}", flush=True)
