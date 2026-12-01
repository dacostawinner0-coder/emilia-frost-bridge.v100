from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import emilia_extra as extra
import emilia_frost as frost


class FakeRole:
    def __init__(self, role_id, position, *, managed=False, default=False, **permissions):
        self.id = role_id
        self.position = position
        self.managed = managed
        self._default = default
        flags = {
            "administrator": False,
            "manage_guild": False,
            "manage_roles": False,
            "ban_members": False,
            "kick_members": False,
            "manage_channels": False,
            "manage_webhooks": False,
        }
        flags.update(permissions)
        self.permissions = SimpleNamespace(**flags)

    def is_default(self):
        return self._default

    def __lt__(self, other):
        return self.position < other.position

    def __eq__(self, other):
        return isinstance(other, FakeRole) and self.id == other.id


class FakeInvite:
    def __init__(self, code, uses, inviter_id):
        self.code = code
        self.uses = uses
        self.inviter = SimpleNamespace(id=inviter_id) if inviter_id is not None else None


class MemberLifecycleTests(unittest.TestCase):
    def test_welcome_template_replaces_known_fields_and_keeps_unknown_ones(self):
        member = SimpleNamespace(mention="<@123>", display_name="Frost User", id=123)
        guild = SimpleNamespace(name="Emilia's server", member_count=42)

        result = frost._render_member_announcement(
            "Bienvenue {member} sur {server} ({member_count}) — {unknown}",
            member,
            guild,
        )

        self.assertEqual(
            result,
            "Bienvenue <@123> sur Emilia's server (42) — {unknown}",
        )

    def test_invite_tracker_detects_only_the_invite_whose_use_count_increased(self):
        invites = [FakeInvite("a1", 5, 77), FakeInvite("b2", 2, 88)]

        detected = frost._find_invite_increase({"a1": 4, "b2": 2}, invites)

        self.assertIsNotNone(detected)
        invite, increase = detected
        self.assertEqual((invite.code, invite.inviter.id, increase), ("a1", 77, 1))

    def test_invite_tracker_does_not_guess_when_changes_are_tied(self):
        invites = [FakeInvite("a1", 5, 77), FakeInvite("b2", 3, 88)]

        self.assertIsNone(
            frost._find_invite_increase({"a1": 4, "b2": 2}, invites)
        )

    def test_role_restore_excludes_unsafe_or_unavailable_roles(self):
        bot_top_role = FakeRole(100, 10)
        safe = FakeRole(10, 3)
        dangerous = FakeRole(11, 4, administrator=True)
        unverified = FakeRole(12, 4)
        managed = FakeRole(13, 4, managed=True)
        above_bot = FakeRole(14, 11)
        guild = SimpleNamespace(
            me=SimpleNamespace(top_role=bot_top_role),
            get_role=lambda role_id: {
                role.id: role
                for role in (safe, dangerous, unverified, managed, above_bot)
            }.get(role_id),
        )
        member = SimpleNamespace(roles=[])

        restored = extra._roles_to_restore(
            guild,
            member,
            [10, 11, 12, 13, 14, 999, "bad-id"],
            unverified_id=12,
        )

        self.assertEqual(restored, [safe])

    def test_member_help_categories_keep_systems_separate_and_show_empty_groups(self):
        self.assertEqual(extra._category_of("givemoney"), "💰 Économie")
        self.assertEqual(extra._category_of("staffup"), "🏅 Staff")
        self.assertEqual(extra._category_of("recrutsetup"), "📋 Recrutement")
        self.assertEqual(extra._category_of("ticketpanel"), "📩 Tickets")
        self.assertEqual(extra._category_of("giveaway"), "🎉 Giveaways")
        self.assertEqual(extra._category_of("bumpset"), "🌍 BumpWorld")
        self.assertIn("🏅 Staff", extra._help_categories_for("member"))
        self.assertIn("📋 Recrutement", extra._help_categories_for("member"))

    def test_slash_help_and_server_specific_message_commands_register(self):
        slash_names = {command.name for command in extra.bot.tree.get_commands()}

        self.assertIn("help", slash_names)
        self.assertIsNotNone(extra.bot.get_command("setwelcomemsg"))
        self.assertIsNotNone(extra.bot.get_command("setgoodbyegif"))
        self.assertIs(extra.bot.get_command("setleavemsg"), extra.bot.get_command("setgoodbyemsg"))
        for command_name in (
            "daily",
            "givemoney",
            "staffup",
            "recrutsetup",
            "bumpset",
            "ticketpanel",
            "giveaway",
            "gwreroll",
        ):
            with self.subTest(command=command_name):
                self.assertIsNotNone(extra.bot.get_command(command_name))

    def test_image_configuration_requires_a_direct_https_image_url(self):
        self.assertEqual(
            extra._parse_config_value(None, "image", "https://cdn.example/welcome.gif")[0],
            "https://cdn.example/welcome.gif",
        )
        self.assertEqual(extra._parse_config_value(None, "image", "off")[0], "")
        with self.assertRaises(ValueError):
            extra._parse_config_value(None, "image", "http://cdn.example/welcome.gif")
        with self.assertRaises(ValueError):
            extra._parse_config_value(None, "image", "https://tenor.com/view/welcome")


class AnnouncementSendTests(unittest.IsolatedAsyncioTestCase):
    async def test_welcome_and_goodbye_use_server_config_and_both_small_avatars(self):
        channel = FakeChannel()
        guild = SimpleNamespace(
            id=456,
            name="Serveur Emilia",
            member_count=8,
            icon=SimpleNamespace(url="https://cdn.example/server.png"),
            get_channel=lambda channel_id: channel if channel_id == 99 else None,
        )
        member = SimpleNamespace(
            id=123,
            mention="<@123>",
            display_name="Membre Test",
            guild=guild,
            display_avatar=SimpleNamespace(url="https://cdn.example/member.png"),
        )
        settings = {
            "welcome_channel_id": "99",
            "welcome_message": "Bienvenue {member_name} sur {server}, vous êtes {member_count}.",
            "welcome_gif_url": "https://cdn.example/welcome.gif",
            "leave_channel_id": "99",
            "goodbye_message": "Au revoir {member_name}, {server} compte {member_count}.",
            "goodbye_gif_url": "https://cdn.example/goodbye.gif",
        }
        db = SimpleNamespace(close=lambda: None)

        with patch.object(frost, "connect", return_value=db), patch.object(
            frost, "config_get", side_effect=lambda _db, _guild_id, key, default=None: settings.get(key, default)
        ):
            await frost._send_member_announcement(member, welcome=True)
            await frost._send_member_announcement(member, welcome=False)

        self.assertEqual(len(channel.sent), 2)
        welcome_embed = channel.sent[0]["embed"]
        goodbye_embed = channel.sent[1]["embed"]
        self.assertIn("Bienvenue Membre Test", welcome_embed.description)
        self.assertEqual(welcome_embed.author.icon_url, guild.icon.url)
        self.assertEqual(welcome_embed.thumbnail.url, member.display_avatar.url)
        self.assertEqual(welcome_embed.image.url, settings["welcome_gif_url"])
        self.assertIn("Au revoir Membre Test", goodbye_embed.description)
        self.assertEqual(goodbye_embed.image.url, settings["goodbye_gif_url"])


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)


if __name__ == "__main__":
    unittest.main()
