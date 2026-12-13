from __future__ import annotations

import unittest
from types import SimpleNamespace

import emilia_extra as extra
import emilia_frost as ef
import emilia_help_patch as help_patch


class HelpPatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        help_patch.apply(extra)

    def test_confirmed_help_categories_are_present_and_other_groups_are_development(self):
        self.assertEqual(
            help_patch.ACTIVE_CATEGORIES,
            ("⚙️ Administration", "🎉 Giveaways", "🛡️ Modération", "🏅 Staff",
             "📋 Recrutement", "🌍 BumpWorld", "📩 Tickets", "💰 Économie"),
        )
        self.assertEqual(extra._category_of("daily"), "💰 Économie")
        self.assertIn("💰 Économie", help_patch._categories(extra, "member"))
        self.assertEqual(help_patch.IN_PROGRESS, "🛠️ En cours de développement")

    def test_all_prefixes_have_independent_audience_kinds(self):
        self.assertEqual(extra._prefix_for("owner", 123), "w.")
        self.assertEqual(extra._prefix_for("staff", 123), "+")
        self.assertEqual(extra._prefix_for("member", None), "!")

    def test_supported_commands_have_descriptions_and_owner_commands_are_not_staff(self):
        for name in ("setlog", "giveaway", "warn", "staffup", "recrutsetup", "bumpset", "ticketpanel"):
            command = extra.bot.get_command(name)
            self.assertIsNotNone(command, name)
            self.assertTrue(command.help, name)
        self.assertEqual(extra.kind_of(extra.bot.get_command("activity")), "owner")
        self.assertEqual(extra.kind_of(extra.bot.get_command("staffup")), "staff")


if __name__ == "__main__":
    unittest.main()
