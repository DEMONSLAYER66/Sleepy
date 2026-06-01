from __future__ import annotations

from dataclasses import dataclass

import discord
from discord import app_commands
from discord.ext import commands


@dataclass(slots=True)
class CommandEntry:
    name: str
    description: str
    kind: str


class HelpPager(discord.ui.View):
    def __init__(self, author_id: int, pages: list[discord.Embed]) -> None:
        super().__init__(timeout=180)
        self.author_id = author_id
        self.pages = pages
        self.index = 0
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.previous_button.disabled = self.index <= 0
        self.next_button.disabled = self.index >= len(self.pages) - 1

    def _current_embed(self) -> discord.Embed:
        return self.pages[self.index]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who ran help can use these buttons.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["HelpPager"],
    ) -> None:
        if self.index > 0:
            self.index -= 1
        self._sync_buttons()
        await interaction.response.edit_message(embed=self._current_embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["HelpPager"],
    ) -> None:
        if self.index < len(self.pages) - 1:
            self.index += 1
        self._sync_buttons()
        await interaction.response.edit_message(embed=self._current_embed(), view=self)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger)
    async def close_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["HelpPager"],
    ) -> None:
        await interaction.response.edit_message(view=None)
        self.stop()

    async def on_timeout(self) -> None:
        self.stop()


class HelpCog(commands.Cog):
    HELP_COLOR = discord.Color.from_rgb(168, 85, 247)

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @staticmethod
    def _normalize_text(value: str | None) -> str:
        return (value or "").strip().lower()

    @staticmethod
    def _command_description(command: commands.Command) -> str:
        return command.help or command.brief or "No description provided."

    def _decorate_page(
        self,
        embed: discord.Embed,
        *,
        page_number: int,
        page_count: int,
        query: str | None,
    ) -> None:
        bot_user = self.bot.user
        if bot_user is not None:
            embed.set_author(
                name=f"{self.bot.user.name} Help Pager",
                icon_url=bot_user.display_avatar.url,
            )

        embed.color = self.HELP_COLOR
        embed.add_field(
            name="How it works",
            value="Use the buttons below to browse slash commands by cog.",
            inline=False,
        )
        if query:
            embed.add_field(name="Search", value=f"`{query}`", inline=True)
        embed.add_field(name="Page", value=f"{page_number}/{page_count}", inline=True)
        embed.set_footer(text="Purple pager • slash commands only")

    def _collect_slash_commands(self) -> dict[str, list[CommandEntry]]:
        commands_by_cog: dict[str, list[CommandEntry]] = {}
        for command in self.bot.tree.walk_commands():
            binding = getattr(command, "binding", None)
            cog_name = getattr(binding, "qualified_name", None) or "No Cog"
            description = getattr(command, "description", None) or "No description provided."
            commands_by_cog.setdefault(cog_name, []).append(
                CommandEntry(
                    name=f"/{command.qualified_name}",
                    description=description,
                    kind="slash",
                )
            )
        return commands_by_cog

    def _build_index(self) -> dict[str, list[CommandEntry]]:
        combined = self._collect_slash_commands()

        for entries in combined.values():
            entries.sort(key=lambda entry: entry.name.lower())

        return dict(sorted(combined.items(), key=lambda item: item[0].lower()))

    def _filter_index(self, query: str | None) -> dict[str, list[CommandEntry]]:
        index = self._build_index()
        normalized_query = self._normalize_text(query)
        if not normalized_query:
            return index

        filtered: dict[str, list[CommandEntry]] = {}
        for cog_name, entries in index.items():
            matching_entries = [
                entry
                for entry in entries
                if normalized_query in cog_name.lower()
                or normalized_query in entry.name.lower()
                or normalized_query in entry.description.lower()
                or normalized_query in entry.kind.lower()
            ]
            if matching_entries:
                filtered[cog_name] = matching_entries
        return filtered

    def _build_pages(self, query: str | None = None) -> list[discord.Embed]:
        index = self._filter_index(query)
        if not index:
            embed = discord.Embed(
                title="Help",
                description="No commands matched your search.",
                color=self.HELP_COLOR,
            )
            return [embed]

        pages: list[discord.Embed] = []
        for cog_name, entries in index.items():
            embed = discord.Embed(
                title=f"✦ {cog_name}",
                description="Command index for this cog.",
                color=self.HELP_COLOR,
            )
            for entry in entries:
                embed.add_field(
                    name=entry.name,
                    value=entry.description,
                    inline=False,
                )
            pages.append(embed)

        pages_count = len(pages)
        for page_number, page in enumerate(pages, start=1):
            self._decorate_page(page, page_number=page_number, page_count=pages_count, query=query)
        return pages

    @app_commands.command(name="help", description="Browse commands by cog, or search commands by name/description.")
    @app_commands.describe(query="Search commands or cogs")
    async def help_command(self, interaction: discord.Interaction, query: str | None = None) -> None:
        """Browse commands by cog, or search commands by name/description."""
        pages = self._build_pages(query)
        if not pages:
            await interaction.response.send_message("No commands found.", ephemeral=True)
            return

        if len(pages) == 1:
            await interaction.response.send_message(embed=pages[0])
            return

        view = HelpPager(interaction.user.id, pages)
        await interaction.response.send_message(embed=pages[0], view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(HelpCog(bot))
