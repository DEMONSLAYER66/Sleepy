from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import cycle
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks


ROOT_DIR = Path(__file__).resolve().parents[1]
QUOTE_FILE = ROOT_DIR / "Info Folder" / "mental_health.txt"


@dataclass(slots=True)
class QuoteLine:
    quote: str
    author: str


class MentalHealthCog(commands.Cog):
    PROMPT_COLOR = discord.Color.from_rgb(168, 85, 247)

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.guild_channels: dict[int, int] = {}
        self.next_prompt_at: dict[int, datetime] = {}
        self.quotes = self._load_quotes()
        self.quote_cycle = cycle(self.quotes)
        self.daily_gratitude.start()

    def cog_unload(self) -> None:
        self.daily_gratitude.cancel()

    def _load_quotes(self) -> list[QuoteLine]:
        quotes: list[QuoteLine] = []

        if QUOTE_FILE.exists():
            for raw_line in QUOTE_FILE.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue

                if "|" in line:
                    quote_text, author_text = line.rsplit("|", 1)
                elif "—" in line:
                    quote_text, author_text = line.rsplit("—", 1)
                else:
                    continue

                quote_text = quote_text.strip().strip('"').strip("'")
                author_text = author_text.strip().strip('"').strip("'")
                if quote_text and author_text:
                    quotes.append(QuoteLine(quote=quote_text, author=author_text))

        if quotes:
            return quotes

        return [
            QuoteLine("What lies behind us and what lies before us are tiny matters compared to what lies within us.", "Ralph Waldo Emerson"),
            QuoteLine("Gratitude turns what we have into enough.", "Aesop"),
            QuoteLine("The only way out is through.", "Robert Frost"),
            QuoteLine("This too shall pass.", "Anonymous"),
            QuoteLine("You do not have to be perfect to be worthy of love.", "Unknown"),
        ]

    def _next_quote(self) -> QuoteLine:
        return next(self.quote_cycle)

    def _build_prompt_embed(self, guild_name: str | None = None) -> discord.Embed:
        quote = self._next_quote()
        embed = discord.Embed(
            title="Daily Gratitude",
            description=f'"{quote.quote}"',
            color=self.PROMPT_COLOR,
            timestamp=discord.utils.utcnow(),
        )
        if guild_name:
            embed.set_author(name=f"{guild_name} Gratitude Prompt")
        embed.add_field(name="Author", value=quote.author, inline=False)
        embed.set_footer(text="Take a second to name one thing you are grateful for today.")
        return embed

    async def _send_prompt(self, channel: discord.abc.Messageable, guild_name: str | None = None) -> None:
        await channel.send(embed=self._build_prompt_embed(guild_name))

    @tasks.loop(minutes=30)
    async def daily_gratitude(self) -> None:
        now = datetime.now(timezone.utc)
        for guild_id, channel_id in list(self.guild_channels.items()):
            next_prompt = self.next_prompt_at.get(guild_id)
            if next_prompt is None or now < next_prompt:
                continue

            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue

            channel = guild.get_channel(channel_id)
            if not isinstance(channel, (discord.TextChannel, discord.Thread)):
                continue

            try:
                await self._send_prompt(channel, guild.name)
            except (discord.Forbidden, discord.HTTPException):
                continue
            self.next_prompt_at[guild_id] = now + timedelta(days=1)

    @daily_gratitude.before_loop
    async def before_daily_gratitude(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(name="gratitude", description="Enable daily gratitude prompts in this channel.")
    async def gratitude(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        channel = interaction.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            await interaction.response.send_message(
                "Use this command in a text channel or thread.",
                ephemeral=True,
            )
            return

        self.guild_channels[interaction.guild.id] = channel.id
        self.next_prompt_at[interaction.guild.id] = datetime.now(timezone.utc) + timedelta(days=1)

        try:
            await self._send_prompt(channel, interaction.guild.name)
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message(
                "I could not post the gratitude prompt in that channel.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            f"Daily gratitude prompts are enabled in {channel.mention}.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MentalHealthCog(bot))
