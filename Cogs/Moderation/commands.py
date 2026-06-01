from __future__ import annotations

import re

import discord
from discord import app_commands
from discord.ext import commands

from Cogs.Storage.service import (
    add_server_log_event,
    append_global_user_event,
    clear_server_setting,
    ensure_server_storage,
    get_global_user_record,
    get_server_summary,
    get_server_user_record,
    set_server_setting,
)


class ModerationCommands(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @staticmethod
    def _extract_id(value: str) -> int | None:
        match = re.search(r"(\d{15,22})", value)
        if not match:
            return None
        try:
            return int(match.group(1))
        except ValueError:
            return None

    @app_commands.command(name="info", description="Show server or user moderation info.")
    @app_commands.rename(info_kind="type")
    @app_commands.describe(info_kind="server or user", info="Server ID or user mention/ID")
    @app_commands.choices(
        info_kind=[
            app_commands.Choice(name="server", value="server"),
            app_commands.Choice(name="user", value="user"),
        ]
    )
    async def info_command(
        self,
        interaction: discord.Interaction,
        info_kind: str,
        info: str | None = None,
    ) -> None:
        info_kind = info_kind.strip().lower()

        if info_kind == "server":
            guild = interaction.guild
            if guild is None:
                await interaction.response.send_message(
                    "This command must be used in a server.",
                    ephemeral=True,
                )
                return

            target_guild = guild
            if info:
                maybe_id = self._extract_id(info)
                if maybe_id is None:
                    await interaction.response.send_message(
                        "Provide a valid server ID.",
                        ephemeral=True,
                    )
                    return
                fetched = self.bot.get_guild(maybe_id)
                if fetched is None:
                    await interaction.response.send_message(
                        "I do not share or cannot access that server.",
                        ephemeral=True,
                    )
                    return
                target_guild = fetched

            ensure_server_storage(target_guild.id, target_guild.name)
            summary = get_server_summary(target_guild.id)
            embed = discord.Embed(
                title="Server Info",
                color=discord.Color.blurple(),
                timestamp=discord.utils.utcnow(),
            )
            embed.add_field(name="Server", value=f"{target_guild.name} ({target_guild.id})", inline=False)
            embed.add_field(name="Tracked Users", value=str(summary["tracked_users"]), inline=True)
            embed.add_field(name="Total Warns", value=str(summary["total_warns"]), inline=True)
            embed.add_field(name="Total Bans", value=str(summary["total_bans"]), inline=True)
            embed.add_field(name="Total Kicks", value=str(summary["total_kicks"]), inline=True)
            await interaction.response.send_message(embed=embed)
            return

        guild = interaction.guild
        target_user_id = interaction.user.id
        if info:
            maybe_id = self._extract_id(info)
            if maybe_id is None:
                await interaction.response.send_message(
                    "Provide a valid user mention or user ID.",
                    ephemeral=True,
                )
                return
            target_user_id = maybe_id

        member = guild.get_member(target_user_id) if guild is not None else None
        user_obj = None
        if member is None:
            try:
                user_obj = await self.bot.fetch_user(target_user_id)
            except (discord.NotFound, discord.HTTPException):
                user_obj = None

        display_name = (
            member.display_name
            if member is not None
            else (user_obj.name if user_obj is not None else str(target_user_id))
        )
        username = (
            member.name
            if member is not None
            else (user_obj.name if user_obj is not None else "unknown")
        )

        server_record = get_server_user_record(guild.id, target_user_id) if guild is not None else None
        global_record = get_global_user_record(target_user_id)

        embed = discord.Embed(
            title="User Info",
            color=discord.Color.green(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="User", value=f"{display_name} ({target_user_id})", inline=False)
        embed.add_field(name="Username", value=username, inline=True)

        if guild is not None:
            embed.add_field(name="Server", value=f"{guild.name} ({guild.id})", inline=False)
            embed.add_field(
                name="Warns",
                value=str((server_record or {}).get("warn_count", 0)),
                inline=True,
            )
            embed.add_field(
                name="Bans",
                value=str((server_record or {}).get("ban_count", 0)),
                inline=True,
            )
            embed.add_field(
                name="Kicks",
                value=str((server_record or {}).get("kick_count", 0)),
                inline=True,
            )
            embed.add_field(
                name="Timeouts Applied",
                value=str((server_record or {}).get("timeout_applied_count", 0)),
                inline=True,
            )
            embed.add_field(
                name="Timeouts Removed",
                value=str((server_record or {}).get("timeout_removed_count", 0)),
                inline=True,
            )

        if global_record:
            embed.add_field(
                name="Global Event Count",
                value=str(global_record.get("event_count", 0)),
                inline=True,
            )
            embed.add_field(
                name="Last Global Event",
                value=str(global_record.get("last_event", "none")),
                inline=True,
            )

        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="warn", description="Warn a member in chat and persist the action to server storage.")
    @app_commands.describe(member="Member to warn", reason="Reason for the warning")
    async def warn_member(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        *,
        reason: str = "No reason provided",
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        if not interaction.user.guild_permissions.manage_messages:
            await interaction.response.send_message("You need Manage Messages to use this command.", ephemeral=True)
            return

        ensure_server_storage(interaction.guild.id, interaction.guild.name)
        add_server_log_event(
            guild_id=interaction.guild.id,
            guild_name=interaction.guild.name,
            event_type="warn",
            reason=reason,
            user_id=member.id,
            moderator_id=interaction.user.id,
            channel_id=interaction.channel.id if interaction.channel else None,
            target_id=member.id,
            username=member.name,
            display_name=member.display_name,
        )
        append_global_user_event(
            user_id=member.id,
            username=member.name,
            display_name=member.display_name,
            event="warn",
            details=reason,
            actor_id=interaction.user.id,
            guild_id=interaction.guild.id,
            guild_name=interaction.guild.name,
        )

        await interaction.response.send_message(f"Warned {member.mention}: {reason}")

    @app_commands.command(name="setlogchannel", description="Set or clear the moderation log channel for this server.")
    @app_commands.describe(channel="Log channel to set, or leave blank to clear it")
    async def set_log_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("You need Manage Server to use this command.", ephemeral=True)
            return

        ensure_server_storage(interaction.guild.id, interaction.guild.name)

        if channel is None:
            clear_server_setting(interaction.guild.id, interaction.guild.name, "mod_log_channel_id")
            await interaction.response.send_message("Cleared the moderation log channel.")
            return

        set_server_setting(
            guild_id=interaction.guild.id,
            guild_name=interaction.guild.name,
            key="mod_log_channel_id",
            value=str(channel.id),
        )
        await interaction.response.send_message(f"Moderation log channel set to {channel.mention}.")

    @app_commands.command(name="initstorage", description="Create this server's DB and CSV storage if missing.")
    async def init_storage(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("You need Manage Server to use this command.", ephemeral=True)
            return

        logs_json, logs_txt, settings_json = ensure_server_storage(interaction.guild.id, interaction.guild.name)
        await interaction.response.send_message(
            "Server storage ready. "
            f"JSON: {logs_json.name} | TXT: {logs_txt.name} | Settings: {settings_json.name}"
        )

    @app_commands.command(name="clear", description="Bulk delete messages in the current channel.")
    @app_commands.describe(amount="Number of messages to delete")
    async def clear_messages(self, interaction: discord.Interaction, amount: int = 5) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        if not interaction.user.guild_permissions.manage_messages:
            await interaction.response.send_message("You need Manage Messages to use this command.", ephemeral=True)
            return

        if amount < 1:
            await interaction.response.send_message("Amount must be at least 1.", ephemeral=True)
            return

        if interaction.channel is None:
            await interaction.response.send_message("This command can only be used in a channel.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        deleted = await interaction.channel.purge(limit=amount + 1)
        add_server_log_event(
            guild_id=interaction.guild.id,
            guild_name=interaction.guild.name,
            event_type="clear_messages",
            reason=f"channel={interaction.channel.id} amount={max(0, len(deleted) - 1)}",
            moderator_id=interaction.user.id,
            channel_id=interaction.channel.id,
            target_id=interaction.channel.id,
        )
        await interaction.followup.send(
            f"Deleted {len(deleted) - 1} message(s).",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ModerationCommands(bot))
