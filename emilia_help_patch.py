"""Prefix-aware help with honest development statuses for the legacy bot."""
from __future__ import annotations

import discord
from discord.ext import commands

import emilia_frost as ef


# These groups are the currently supported help categories. Other command groups
# remain discoverable as categories, but are explicitly marked in development.
ACTIVE_CATEGORIES = (
    "⚙️ Administration",
    "🎉 Giveaways",
    "🛡️ Modération",
    "🏅 Staff",
    "📋 Recrutement",
    "🌍 BumpWorld",
    "📩 Tickets",
    "💰 Économie",
)
IN_PROGRESS = "🛠️ En cours de développement"
ABOUT_VALUE = "__emilia_help_about__"
TITLES = {"member": "Commandes membres", "staff": "Commandes staff", "owner": "Commandes propriétaire"}
PERMISSIONS = {
    "member": "Tous les membres",
    "staff": "Staff, modérateurs et administrateurs selon les permissions vérifiées par la commande",
    "owner": "Propriétaire du bot uniquement",
}


def _command_kind(extra, command):
    root = command.root_parent or command
    return extra.kind_of(root)


def _category_for(extra, command):
    return extra._category_of(command.name)


def _active_commands(extra, kind, category):
    return sorted(
        (command for command in extra.bot.commands
         if not command.hidden
         and _command_kind(extra, command) == kind
         and _category_for(extra, command) == category),
        key=lambda command: command.name,
    )


def _categories(extra, kind):
    # Keep every real category visible, including empty/in-progress ones, while
    # ensuring the seven confirmed systems always appear in the menu.
    existing = list(extra.CATEGORIES)
    for category in ACTIVE_CATEGORIES:
        if category not in existing:
            existing.append(category)
    known = {_category_for(extra, c) for c in extra.bot.commands if not c.hidden
             and _command_kind(extra, c) == kind}
    return existing + sorted(known - set(existing))


def _description(command):
    text = (command.help or command.brief or "Description à compléter.").strip()
    return text[:1000]


def _line(extra, command, prefix):
    return (f"**{prefix}{command.qualified_name}** — {_description(command)}\n"
            f"*Exemple : `{extra._example(command, prefix)}`*")


def apply(extra):
    """Replace legacy help command and slash route after command registration."""
    bot = extra.bot
    for name in ("help", "aide", "commandes"):
        bot.remove_command(name)

    class CategorySelect(discord.ui.Select):
        def __init__(self, kind):
            self.kind = kind
            options = [discord.SelectOption(label="À propos d’Emilia", value=ABOUT_VALUE, emoji="❄")]
            options.extend(discord.SelectOption(label=category[:100], value=category)
                           for category in _categories(extra, kind))
            super().__init__(placeholder="Choisis une catégorie…", options=options[:25],
                             custom_id=f"emilia_help_v2_{kind}")

        async def callback(self, interaction: discord.Interaction):
            if self.values[0] == ABOUT_VALUE:
                embed = extra.frost_embed(
                    title="❄ Aide Emilia Frost",
                    desc=("`!help` — membres\n`+help` — staff et administration\n"
                          "`w.help` — propriétaire\n\nLes fonctions non confirmées sont indiquées comme "
                          f"**{IN_PROGRESS}** et ne sont pas annoncées comme opérationnelles."),
                    color=extra.FROST,
                )
                await interaction.response.edit_message(embed=embed, view=self.view)
                return
            category = self.values[0]
            prefix = extra._prefix_for(self.kind, interaction.guild.id if interaction.guild else None)
            if category not in ACTIVE_CATEGORIES:
                description = f"🚧 **{IN_PROGRESS}**\n\nLes commandes de cette catégorie sont masquées jusqu’à vérification et validation."
                footer = IN_PROGRESS
            else:
                commands_in_category = _active_commands(extra, self.kind, category)
                if commands_in_category:
                    description = "\n\n".join(_line(extra, command, prefix)
                                                 for command in commands_in_category)[:3900]
                    footer = f"{len(commands_in_category)} commande(s) disponible(s) · détail : {prefix}help <commande>"
                else:
                    description = f"🚧 **{IN_PROGRESS}**\n\nAucune commande utilisable n’est actuellement enregistrée dans cette catégorie pour ce préfixe."
                    footer = IN_PROGRESS
            embed = extra.frost_embed(title=f"❄ {category}", desc=description, color=extra.ICE)
            embed.set_footer(text=footer)
            await interaction.response.edit_message(embed=embed, view=self.view)

    class HelpView(discord.ui.View):
        def __init__(self, kind):
            super().__init__(timeout=None)
            self.add_item(CategorySelect(kind))

    @bot.command(name="help", aliases=["aide", "commandes"],
                 help="Aide interactive filtrée par préfixe et catégories validées. [commande]")
    async def help_command(ctx, *, topic: str = ""):
        used_prefix = (ctx.prefix or "").strip().lower()
        kind = "owner" if used_prefix == "w." else "staff" if used_prefix == "+" else "member"
        prefix = extra._prefix_for(kind, ctx.guild.id if ctx.guild else None)
        topic = topic.strip().lower().lstrip("+!/")
        if topic.startswith("w."):
            topic = topic[2:]
        if topic:
            command = next((candidate for candidate in _active_commands(extra, kind, _category_for(extra, c))
                            for c in [candidate]
                            if candidate.name == topic or topic in candidate.aliases), None)
            if command is None:
                # Commands in unfinished categories deliberately do not get represented as usable.
                await ctx.send(f"❄ `{topic}` est introuvable ou **{IN_PROGRESS}**. Tape `{prefix}help` pour les catégories.")
                return
            embed = extra.frost_embed(
                title=f"❄ {prefix}{command.name}",
                desc=_description(command), color=extra.ICE,
                fields=[("Syntaxe", f"`{extra._syntax(command, prefix)}`", False),
                        ("Exemple", f"`{extra._example(command, prefix)}`", False),
                        ("Alias", ", ".join(f"`{alias}`" for alias in command.aliases) or "—", True),
                        ("Permissions", PERMISSIONS[kind], False)],
            )
            await ctx.send(embed=embed)
            return
        command_count = sum(len(_active_commands(extra, kind, cat)) for cat in ACTIVE_CATEGORIES)
        categories = _categories(extra, kind)
        embed = extra.frost_embed(
            title=f"❄ {TITLES[kind]} — `{prefix}`",
            desc=f"**{command_count}** commande(s) validée(s).\n\nChoisis une catégorie. "
                 f"Les catégories non validées affichent **{IN_PROGRESS}**.",
            color=extra.FROST,
        )
        await ctx.send(embed=embed, view=HelpView(kind))

    # Replace the tree command too; its permission-dependent view mirrors text help.
    bot.tree.remove_command("help", type=discord.AppCommandType.chat_input)

    @bot.tree.command(name="help", description="Aide Emilia Frost filtrée par catégorie")
    async def slash_help(interaction: discord.Interaction):
        guild = interaction.guild
        user = interaction.user
        if ef.OWNER_ID and user.id == ef.OWNER_ID:
            kind = "owner"
        elif guild and (user.id == guild.owner_id or user.guild_permissions.administrator
                        or user.guild_permissions.moderate_members):
            kind = "staff"
        else:
            kind = "member"
        prefix = extra._prefix_for(kind, guild.id if guild else None)
        command_count = sum(len(_active_commands(extra, kind, cat)) for cat in ACTIVE_CATEGORIES)
        embed = extra.frost_embed(
            title=f"❄ Aide — {TITLES[kind]}",
            desc=f"**{command_count}** commande(s) validée(s). Choisis une catégorie ci-dessous. "
                 f"Les autres sont marquées **{IN_PROGRESS}**.",
            color=extra.FROST,
        )
        await interaction.response.send_message(embed=embed, view=HelpView(kind), ephemeral=True)

    # Persistent views for help menus posted before/after a restart.
    for kind in ("member", "staff", "owner"):
        bot.add_view(HelpView(kind))
