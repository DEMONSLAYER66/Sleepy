from __future__ import annotations

import re
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

import discord
from discord.ext import commands

from Cogs.Storage.service import (
    add_server_log_event,
    append_global_user_event,
    ensure_server_storage,
    get_server_setting,
)


ROOT_DIR = Path(__file__).resolve().parents[2]


def get_mod_log_channel_id(guild_id: int) -> int | None:
    channel_id = get_server_setting(guild_id, "mod_log_channel_id")
    if channel_id is None:
        return None

    try:
        return int(channel_id)
    except (TypeError, ValueError):
        return None


class ModerationAutomation(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._link_pattern = re.compile(r"https?://\S+", flags=re.IGNORECASE)
        self._message_times: dict[tuple[int, int], deque[float]] = defaultdict(deque)
        self._join_times: dict[int, deque[float]] = defaultdict(deque)
        self._suspicious_keywords = (
            "nitro",
            "freegift",
            "free-gift",
            "airdrop",
            "steamcommunity",
            "login",
            "verify",
            "crypto",
            "wallet",
        )

    async def _send_log(self, guild: discord.Guild, embed: discord.Embed) -> None:
        channel_id = get_mod_log_channel_id(guild.id)
        if channel_id is None:
            return

        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                fetched = await guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
            if not isinstance(fetched, discord.TextChannel):
                return
            channel = fetched

        await channel.send(embed=embed)

    @staticmethod
    def _event_label(event_type: str) -> str:
        return event_type.replace("_", " ").title()

    @staticmethod
    def _format_id(value: int | None) -> str:
        return f"`{value}`" if value is not None else "[not set]"

    @staticmethod
    def _format_metadata(metadata: dict[str, str | int | bool | None] | None) -> str | None:
        if not metadata:
            return None

        lines: list[str] = []
        for key, value in metadata.items():
            if value is None:
                formatted = "[none]"
            elif isinstance(value, bool):
                formatted = "yes" if value else "no"
            else:
                formatted = str(value)
            lines.append(f"**{key.replace('_', ' ').title()}:** {formatted}")

        return "\n".join(lines)

    def _base_embed(self, guild: discord.Guild, title: str, color: discord.Color) -> discord.Embed:
        embed = discord.Embed(title=title, color=color)
        embed.timestamp = discord.utils.utcnow()
        embed.set_author(
            name=f"{guild.name} moderation log",
            icon_url=guild.icon.url if guild.icon else discord.Embed.Empty,
        )
        embed.set_footer(
            text=f"Event: {self._event_label(title)} • Guild ID: {guild.id}",
        )
        return embed

    @staticmethod
    def _short(text: str | None, limit: int = 900) -> str:
        if not text:
            return "[none]"
        if len(text) <= limit:
            return text
        return text[: limit - 3] + "..."

    def _extract_links(self, text: str | None) -> list[str]:
        if not text:
            return []
        return self._link_pattern.findall(text)

    @staticmethod
    def _format_permission_name(name: str) -> str:
        return name.replace("_", " ").title()

    @staticmethod
    def _overwrite_target_key(target: discord.abc.Snowflake) -> tuple[str, int]:
        return (target.__class__.__name__, target.id)

    @staticmethod
    def _overwrite_target_label(target: discord.abc.Snowflake) -> str:
        if isinstance(target, discord.Role):
            return target.mention
        if isinstance(target, discord.Member):
            return target.mention
        if isinstance(target, discord.User):
            return f"@{target.name}"
        return getattr(target, "mention", None) or getattr(target, "name", str(target))

    def _collect_overwrite_changes(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel,
    ) -> list[tuple[str, list[str]]]:
        before_overwrites = {
            self._overwrite_target_key(target): (target, overwrite)
            for target, overwrite in before.overwrites.items()
        }
        after_overwrites = {
            self._overwrite_target_key(target): (target, overwrite)
            for target, overwrite in after.overwrites.items()
        }

        changes: list[tuple[str, list[str]]] = []
        for key in sorted(set(before_overwrites) | set(after_overwrites), key=lambda item: (item[0], item[1])):
            before_target, before_overwrite = before_overwrites.get(key, (None, discord.PermissionOverwrite()))
            after_target, after_overwrite = after_overwrites.get(key, (None, discord.PermissionOverwrite()))
            target = after_target or before_target
            if target is None:
                continue

            target_changes: list[str] = []
            for permission_name in sorted(discord.Permissions.VALID_FLAGS):
                before_value = getattr(before_overwrite, permission_name)
                after_value = getattr(after_overwrite, permission_name)
                if before_value == after_value:
                    continue

                formatted_name = self._format_permission_name(permission_name)
                if after_value is True:
                    target_changes.append(f"✅ {formatted_name}")
                elif after_value is False:
                    target_changes.append(f"🚫 {formatted_name}")
                else:
                    target_changes.append(f"↩️ {formatted_name}")

            if target_changes:
                changes.append((self._overwrite_target_label(target), target_changes))

        return changes

    async def _find_channel_update_actor(
        self,
        guild: discord.Guild,
        channel_id: int,
    ) -> discord.abc.User | None:
        try:
            async for entry in guild.audit_logs(limit=6, action=discord.AuditLogAction.channel_update):
                target_id = getattr(entry.target, "id", None)
                if target_id != channel_id:
                    continue
                created_at = getattr(entry, "created_at", None)
                if created_at is not None:
                    age = (discord.utils.utcnow() - created_at).total_seconds()
                    if age > 30:
                        continue
                return entry.user
        except (discord.Forbidden, discord.HTTPException):
            return None
        return None

    async def _log_channel_permission_update(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel,
    ) -> None:
        overwrite_changes = self._collect_overwrite_changes(before, after)
        if not overwrite_changes:
            return

        guild = after.guild
        actor = await self._find_channel_update_actor(guild, after.id)
        embed = discord.Embed(
            title=f"Channel Permissions Updated: `{after.name}`",
            color=discord.Color.gold(),
            timestamp=discord.utils.utcnow(),
        )
        embed.set_author(
            name=f"{guild.name} moderation log",
            icon_url=guild.icon.url if guild.icon else discord.Embed.Empty,
        )
        embed.add_field(
            name="Permissions",
            value="\n\n".join(
                f"↳ **{target_label}**\n" + "\n".join(permission_lines)
                for target_label, permission_lines in overwrite_changes[:6]
            ),
            inline=False,
        )
        if len(overwrite_changes) > 6:
            embed.add_field(
                name="Additional Changes",
                value=f"{len(overwrite_changes) - 6} more overwrite target(s) changed.",
                inline=False,
            )

        if actor is not None:
            embed.add_field(name="Responsible Moderator", value=actor.mention, inline=False)
            embed.set_thumbnail(url=actor.display_avatar.url)
        else:
            embed.add_field(name="Responsible Moderator", value="Unknown", inline=False)

        embed.add_field(name="Channel", value=after.mention, inline=True)
        embed.add_field(name="Channel ID", value=self._format_id(after.id), inline=True)
        embed.set_footer(text=f"Event: Channel Permission Update • Guild ID: {guild.id}")

        await self._send_log(guild, embed)
        add_server_log_event(
            guild_id=guild.id,
            guild_name=guild.name,
            event_type="channel_permissions_update",
            reason=f"Permissions updated for channel {after.name}",
            moderator_id=getattr(actor, "id", None),
            channel_id=after.id,
            target_id=after.id,
            metadata={
                "overwrite_targets_changed": len(overwrite_changes),
            },
            username=getattr(actor, "name", None),
            display_name=getattr(actor, "display_name", None),
        )

    @staticmethod
    def _push_window(queue: deque[float], now_ts: float, window_seconds: int) -> int:
        queue.append(now_ts)
        while queue and (now_ts - queue[0]) > window_seconds:
            queue.popleft()
        return len(queue)

    async def _log_embed_event(
        self,
        guild: discord.Guild,
        title: str,
        color: discord.Color,
        event_type: str,
        *,
        reason: str | None = None,
        user_id: int | None = None,
        moderator_id: int | None = None,
        channel_id: int | None = None,
        message_id: int | None = None,
        target_id: int | None = None,
        metadata: dict[str, str | int | bool | None] | None = None,
        username: str | None = None,
        display_name: str | None = None,
        fields: list[tuple[str, str, bool]] | None = None,
    ) -> None:
        ensure_server_storage(guild.id, guild.name)

        resolved_username = username
        resolved_display_name = display_name
        tracked_id = target_id or user_id
        if tracked_id is not None and (resolved_username is None or resolved_display_name is None):
            member = guild.get_member(tracked_id)
            if member is not None:
                resolved_username = resolved_username or member.name
                resolved_display_name = resolved_display_name or member.display_name

        embed = self._base_embed(guild, title, color)
        if reason:
            embed.description = self._short(reason, 3500)

        core_fields: list[tuple[str, str, bool]] = []
        if target_id is not None:
            target_label = resolved_display_name or resolved_username or "Unknown target"
            core_fields.append(("Target", f"{target_label} ({self._format_id(target_id)})", False))
        if moderator_id is not None:
            core_fields.append(("Moderator", self._format_id(moderator_id), True))
        if channel_id is not None:
            channel = guild.get_channel(channel_id)
            channel_label = channel.mention if channel is not None else self._format_id(channel_id)
            core_fields.append(("Channel", channel_label, True))
        if message_id is not None:
            core_fields.append(("Message", self._format_id(message_id), True))

        for name, value, inline in core_fields:
            embed.add_field(name=name, value=self._short(value), inline=inline)

        for name, value, inline in fields or []:
            embed.add_field(name=name, value=self._short(value), inline=inline)

        metadata_text = self._format_metadata(metadata)
        if metadata_text:
            embed.add_field(name="Metadata", value=self._short(metadata_text, 1000), inline=False)

        await self._send_log(guild, embed)
        add_server_log_event(
            guild_id=guild.id,
            guild_name=guild.name,
            event_type=event_type,
            reason=reason,
            user_id=user_id,
            moderator_id=moderator_id,
            channel_id=channel_id,
            message_id=message_id,
            target_id=target_id,
            metadata=metadata,
            username=resolved_username,
            display_name=resolved_display_name,
        )

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        ensure_server_storage(guild.id, guild.name)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            ensure_server_storage(guild.id, guild.name)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return

        now_ts = discord.utils.utcnow().timestamp()
        spam_count = self._push_window(
            self._message_times[(message.guild.id, message.author.id)],
            now_ts,
            window_seconds=8,
        )

        links = self._extract_links(message.content)
        mention_count = len(message.mentions)
        suspicious_link = bool(links) and any(
            key in message.content.lower() for key in self._suspicious_keywords
        )

        if mention_count >= 8:
            await self._log_embed_event(
                guild=message.guild,
                title="Mass Mention Detection",
                color=discord.Color.red(),
                event_type="mass_mention_detection",
                reason=f"Message has {mention_count} mentions.",
                user_id=message.author.id,
                channel_id=message.channel.id,
                message_id=message.id,
                target_id=message.author.id,
                metadata={"mention_count": mention_count},
            )

        if suspicious_link:
            await self._log_embed_event(
                guild=message.guild,
                title="Scam/Phishing Link Detection",
                color=discord.Color.red(),
                event_type="scam_phishing_detection",
                reason="Suspicious link keywords detected.",
                user_id=message.author.id,
                channel_id=message.channel.id,
                message_id=message.id,
                target_id=message.author.id,
                metadata={"links": len(links)},
            )

        if spam_count >= 7:
            await self._log_embed_event(
                guild=message.guild,
                title="Spam Detection",
                color=discord.Color.red(),
                event_type="spam_detection",
                reason=f"User sent {spam_count} messages in 8 seconds.",
                user_id=message.author.id,
                channel_id=message.channel.id,
                message_id=message.id,
                target_id=message.author.id,
                metadata={"messages_in_window": spam_count, "window_seconds": 8},
            )

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if before.guild is None or before.author.bot:
            return
        if before.content == after.content:
            return

        await self._log_embed_event(
            guild=before.guild,
            title="Message Edited",
            color=discord.Color.gold(),
            event_type="message_edit",
            reason=f"Before: {before.content or '[none]'}\nAfter: {after.content or '[none]'}",
            user_id=before.author.id,
            channel_id=before.channel.id,
            message_id=before.id,
            target_id=before.author.id,
            metadata={
                "before_links": len(self._extract_links(before.content)),
                "after_links": len(self._extract_links(after.content)),
            },
        )

        append_global_user_event(
            user_id=before.author.id,
            username=before.author.name,
            display_name=getattr(before.author, "display_name", before.author.name),
            event="message_edit",
            details=f"guild={before.guild.id} channel={before.channel.id} message={before.id}",
            guild_id=before.guild.id,
            guild_name=before.guild.name,
        )

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return

        links = self._extract_links(message.content)
        await self._log_embed_event(
            guild=message.guild,
            title="Message Deleted",
            color=discord.Color.orange(),
            event_type="message_delete",
            reason=message.content or "[no text content]",
            user_id=message.author.id,
            channel_id=message.channel.id,
            message_id=message.id,
            target_id=message.author.id,
            metadata={
                "attachments": len(message.attachments),
                "embeds": len(message.embeds),
                "stickers": len(message.stickers),
                "mentions": len(message.mentions),
                "links": len(links),
            },
            fields=[
                ("Author", f"{message.author} ({message.author.id})", False),
                ("Channel", message.channel.mention, True),
                ("Message ID", str(message.id), True),
                ("Attachments", str(len(message.attachments)), True),
                ("Embeds", str(len(message.embeds)), True),
                ("Stickers", str(len(message.stickers)), True),
                ("Mentions", str(len(message.mentions)), True),
                ("Links", str(len(links)), True),
            ],
        )

        append_global_user_event(
            user_id=message.author.id,
            username=message.author.name,
            display_name=getattr(message.author, "display_name", message.author.name),
            event="message_delete",
            details=f"guild={message.guild.id} channel={message.channel.id} message={message.id}",
            guild_id=message.guild.id,
            guild_name=message.guild.name,
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        account_age_seconds = (discord.utils.utcnow() - member.created_at).total_seconds()
        now_ts = discord.utils.utcnow().timestamp()
        join_count = self._push_window(
            self._join_times[member.guild.id],
            now_ts,
            window_seconds=20,
        )
        await self._log_embed_event(
            guild=member.guild,
            title="Member Joined",
            color=discord.Color.green(),
            event_type="member_join",
            reason="Member joined server",
            user_id=member.id,
            target_id=member.id,
            metadata={"account_age_seconds": int(account_age_seconds)},
            fields=[
                ("Member", f"{member} ({member.id})", False),
                ("Account Created", discord.utils.format_dt(member.created_at, style="R"), True),
            ],
        )
        append_global_user_event(
            user_id=member.id,
            username=member.name,
            display_name=member.display_name,
            event="member_join",
            details="member joined server",
            guild_id=member.guild.id,
            guild_name=member.guild.name,
        )

        if account_age_seconds <= 3 * 24 * 60 * 60:
            await self._log_embed_event(
                guild=member.guild,
                title="New Account Detection",
                color=discord.Color.orange(),
                event_type="new_account_detection",
                reason="Newly created account joined.",
                user_id=member.id,
                target_id=member.id,
                metadata={"account_age_seconds": int(account_age_seconds)},
            )

        if join_count >= 6:
            await self._log_embed_event(
                guild=member.guild,
                title="Anti-Raid Detection",
                color=discord.Color.red(),
                event_type="anti_raid_detection",
                reason=f"{join_count} joins detected in 20 seconds.",
                target_id=member.id,
                metadata={"joins_in_window": join_count, "window_seconds": 20},
            )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        await self._log_embed_event(
            guild=member.guild,
            title="Member Left",
            color=discord.Color.red(),
            event_type="member_remove",
            reason="Member left server",
            user_id=member.id,
            target_id=member.id,
            fields=[("Member", f"{member} ({member.id})", False)],
        )
        append_global_user_event(
            user_id=member.id,
            username=member.name,
            display_name=member.display_name,
            event="member_remove",
            details="member left server",
            guild_id=member.guild.id,
            guild_name=member.guild.name,
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if before.nick != after.nick:
            await self._log_embed_event(
                guild=after.guild,
                title="Nickname Changed",
                color=discord.Color.gold(),
                event_type="nickname_change",
                reason=f"Before: {before.nick or '[none]'} | After: {after.nick or '[none]'}",
                user_id=after.id,
                target_id=after.id,
            )

        before_roles = {role.id for role in before.roles}
        after_roles = {role.id for role in after.roles}
        added_roles = [role.name for role in after.roles if role.id in (after_roles - before_roles)]
        removed_roles = [role.name for role in before.roles if role.id in (before_roles - after_roles)]

        if added_roles:
            await self._log_embed_event(
                guild=after.guild,
                title="Roles Added",
                color=discord.Color.green(),
                event_type="roles_added",
                reason=", ".join(added_roles),
                user_id=after.id,
                target_id=after.id,
            )
        if removed_roles:
            await self._log_embed_event(
                guild=after.guild,
                title="Roles Removed",
                color=discord.Color.orange(),
                event_type="roles_removed",
                reason=", ".join(removed_roles),
                user_id=after.id,
                target_id=after.id,
            )

        before_timeout = getattr(before, "communication_disabled_until", None)
        if before_timeout is None:
            before_timeout = getattr(before, "timed_out_until", None)

        after_timeout = getattr(after, "communication_disabled_until", None)
        if after_timeout is None:
            after_timeout = getattr(after, "timed_out_until", None)

        if before_timeout != after_timeout:
            if after_timeout and after_timeout > discord.utils.utcnow():
                await self._log_embed_event(
                    guild=after.guild,
                    title="Timeout Applied",
                    color=discord.Color.red(),
                    event_type="timeout_applied",
                    reason=f"Until {discord.utils.format_dt(after_timeout, style='F')}",
                    user_id=after.id,
                    target_id=after.id,
                )
            else:
                await self._log_embed_event(
                    guild=after.guild,
                    title="Timeout Removed",
                    color=discord.Color.green(),
                    event_type="timeout_removed",
                    reason="Timeout cleared",
                    user_id=after.id,
                    target_id=after.id,
                )

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User) -> None:
        if before.name == after.name and before.display_avatar.url == after.display_avatar.url:
            return

        for guild in self.bot.guilds:
            member = guild.get_member(after.id)
            if member is None:
                continue

            if before.name != after.name:
                await self._log_embed_event(
                    guild=guild,
                    title="Username Changed",
                    color=discord.Color.gold(),
                    event_type="username_change",
                    reason=f"Before: {before.name} | After: {after.name}",
                    user_id=after.id,
                    target_id=after.id,
                )

            if before.display_avatar.url != after.display_avatar.url:
                await self._log_embed_event(
                    guild=guild,
                    title="Avatar Changed",
                    color=discord.Color.gold(),
                    event_type="avatar_change",
                    reason="User avatar updated",
                    user_id=after.id,
                    target_id=after.id,
                )

            append_global_user_event(
                user_id=after.id,
                username=after.name,
                display_name=member.display_name,
                event="user_profile_update",
                details="username/avatar update",
                guild_id=guild.id,
                guild_name=guild.name,
            )

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        await self._log_embed_event(
            guild=guild,
            title="Member Banned",
            color=discord.Color.red(),
            event_type="ban",
            reason="User banned",
            user_id=user.id,
            target_id=user.id,
        )

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        await self._log_embed_event(
            guild=guild,
            title="Member Unbanned",
            color=discord.Color.green(),
            event_type="unban",
            reason="User unbanned",
            user_id=user.id,
            target_id=user.id,
        )

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        guild = invite.guild
        if guild is None:
            return
        await self._log_embed_event(
            guild=guild,
            title="Invite Created",
            color=discord.Color.blurple(),
            event_type="invite_create",
            reason=f"Code: {invite.code}",
            user_id=getattr(invite.inviter, "id", None),
            channel_id=getattr(invite.channel, "id", None),
            metadata={"max_uses": invite.max_uses, "temporary": invite.temporary},
        )

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        guild = invite.guild
        if guild is None:
            return
        await self._log_embed_event(
            guild=guild,
            title="Invite Deleted",
            color=discord.Color.orange(),
            event_type="invite_delete",
            reason=f"Code: {invite.code}",
            channel_id=getattr(invite.channel, "id", None),
        )

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction: discord.Reaction, user: discord.abc.User) -> None:
        message = reaction.message
        if message.guild is None or getattr(user, "bot", False):
            return
        await self._log_embed_event(
            guild=message.guild,
            title="Reaction Added",
            color=discord.Color.blurple(),
            event_type="reaction_add",
            reason=str(reaction.emoji),
            user_id=user.id,
            channel_id=message.channel.id,
            message_id=message.id,
            target_id=user.id,
        )

    @commands.Cog.listener()
    async def on_reaction_remove(self, reaction: discord.Reaction, user: discord.abc.User) -> None:
        message = reaction.message
        if message.guild is None or getattr(user, "bot", False):
            return
        await self._log_embed_event(
            guild=message.guild,
            title="Reaction Removed",
            color=discord.Color.orange(),
            event_type="reaction_remove",
            reason=str(reaction.emoji),
            user_id=user.id,
            channel_id=message.channel.id,
            message_id=message.id,
            target_id=user.id,
        )

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild

        if before.channel != after.channel:
            if before.channel is None and after.channel is not None:
                await self._log_embed_event(
                    guild=guild,
                    title="Voice Join",
                    color=discord.Color.green(),
                    event_type="voice_join",
                    reason=f"Joined {after.channel.name}",
                    user_id=member.id,
                    channel_id=after.channel.id,
                    target_id=member.id,
                )
            elif before.channel is not None and after.channel is None:
                await self._log_embed_event(
                    guild=guild,
                    title="Voice Leave",
                    color=discord.Color.orange(),
                    event_type="voice_leave",
                    reason=f"Left {before.channel.name}",
                    user_id=member.id,
                    channel_id=before.channel.id,
                    target_id=member.id,
                )
            elif before.channel is not None and after.channel is not None:
                await self._log_embed_event(
                    guild=guild,
                    title="Voice Move",
                    color=discord.Color.blurple(),
                    event_type="voice_move",
                    reason=f"{before.channel.name} -> {after.channel.name}",
                    user_id=member.id,
                    channel_id=after.channel.id,
                    target_id=member.id,
                )

        if before.self_mute != after.self_mute:
            await self._log_embed_event(
                guild=guild,
                title="Self Mute Changed",
                color=discord.Color.gold(),
                event_type="voice_self_mute",
                reason=f"self_mute={after.self_mute}",
                user_id=member.id,
                target_id=member.id,
            )

        if before.self_deaf != after.self_deaf:
            await self._log_embed_event(
                guild=guild,
                title="Self Deafen Changed",
                color=discord.Color.gold(),
                event_type="voice_self_deafen",
                reason=f"self_deaf={after.self_deaf}",
                user_id=member.id,
                target_id=member.id,
            )

        if before.mute != after.mute:
            await self._log_embed_event(
                guild=guild,
                title="Server Mute Changed",
                color=discord.Color.red() if after.mute else discord.Color.green(),
                event_type="voice_server_mute",
                reason=f"server_mute={after.mute}",
                user_id=member.id,
                target_id=member.id,
            )

        if before.deaf != after.deaf:
            await self._log_embed_event(
                guild=guild,
                title="Server Deafen Changed",
                color=discord.Color.red() if after.deaf else discord.Color.green(),
                event_type="voice_server_deafen",
                reason=f"server_deaf={after.deaf}",
                user_id=member.id,
                target_id=member.id,
            )

        if before.self_stream != after.self_stream:
            await self._log_embed_event(
                guild=guild,
                title="Stream Status Changed",
                color=discord.Color.blurple(),
                event_type="voice_stream",
                reason=f"streaming={after.self_stream}",
                user_id=member.id,
                target_id=member.id,
            )

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        guild = thread.guild
        if guild is None:
            return
        is_forum = isinstance(thread.parent, discord.ForumChannel)
        await self._log_embed_event(
            guild=guild,
            title="Forum Post Created" if is_forum else "Thread Created",
            color=discord.Color.blurple(),
            event_type="forum_post_create" if is_forum else "thread_create",
            reason=f"Thread: {thread.name}",
            channel_id=thread.id,
            metadata={"parent_id": getattr(thread.parent, "id", None)},
        )

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread) -> None:
        guild = thread.guild
        if guild is None:
            return
        is_forum = isinstance(thread.parent, discord.ForumChannel)
        await self._log_embed_event(
            guild=guild,
            title="Forum Post Deleted" if is_forum else "Thread Deleted",
            color=discord.Color.orange(),
            event_type="forum_post_delete" if is_forum else "thread_delete",
            reason=f"Thread: {thread.name}",
            channel_id=thread.id,
            metadata={"parent_id": getattr(thread.parent, "id", None)},
        )

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        guild = after.guild
        if guild is None:
            return
        is_forum = isinstance(after.parent, discord.ForumChannel)

        if before.name != after.name:
            await self._log_embed_event(
                guild=guild,
                title="Forum Post Edited" if is_forum else "Thread Renamed",
                color=discord.Color.gold(),
                event_type="forum_post_edit" if is_forum else "thread_rename",
                reason=f"{before.name} -> {after.name}",
                channel_id=after.id,
            )

        if before.archived != after.archived:
            await self._log_embed_event(
                guild=guild,
                title="Thread Archived" if after.archived else "Thread Unarchived",
                color=discord.Color.orange() if after.archived else discord.Color.green(),
                event_type="thread_archived" if after.archived else "thread_unarchived",
                reason=f"Thread: {after.name}",
                channel_id=after.id,
            )

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        await self._log_embed_event(
            guild=channel.guild,
            title="Channel Created",
            color=discord.Color.green(),
            event_type="channel_create",
            reason=f"{channel.name} ({channel.id})",
            channel_id=channel.id,
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self._log_embed_event(
            guild=channel.guild,
            title="Channel Deleted",
            color=discord.Color.red(),
            event_type="channel_delete",
            reason=f"{channel.name} ({channel.id})",
            channel_id=channel.id,
        )

    @commands.Cog.listener()
    async def on_guild_channel_update(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel,
    ) -> None:
        reasons: list[str] = []
        if before.overwrites != after.overwrites:
            await self._log_channel_permission_update(before, after)

        if before.name != after.name:
            reasons.append(f"name: {before.name} -> {after.name}")
        if before.position != after.position:
            reasons.append(f"position: {before.position} -> {after.position}")

        if not reasons:
            return
        await self._log_embed_event(
            guild=after.guild,
            title="Channel Updated",
            color=discord.Color.gold(),
            event_type="channel_update",
            reason=" | ".join(reasons),
            channel_id=after.id,
        )

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        await self._log_embed_event(
            guild=channel.guild,
            title="Webhook Updated",
            color=discord.Color.blurple(),
            event_type="webhook_update",
            reason=f"Webhook change in {channel.name}",
            channel_id=channel.id,
        )

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        if before.name != after.name:
            await self._log_embed_event(
                guild=after,
                title="Server Name Changed",
                color=discord.Color.gold(),
                event_type="server_name_change",
                reason=f"{before.name} -> {after.name}",
            )

        if before.icon != after.icon:
            await self._log_embed_event(
                guild=after,
                title="Server Icon Changed",
                color=discord.Color.gold(),
                event_type="server_icon_change",
                reason="Server icon updated",
            )

        if before.verification_level != after.verification_level:
            await self._log_embed_event(
                guild=after,
                title="Verification Level Changed",
                color=discord.Color.gold(),
                event_type="verification_level_change",
                reason=f"{before.verification_level} -> {after.verification_level}",
            )

        if before.premium_subscription_count != after.premium_subscription_count:
            await self._log_embed_event(
                guild=after,
                title="Boost Count Updated",
                color=discord.Color.blurple(),
                event_type="boost_update",
                reason=(
                    f"{before.premium_subscription_count} -> "
                    f"{after.premium_subscription_count}"
                ),
            )

    @commands.Cog.listener()
    async def on_automod_action(self, execution: Any) -> None:
        guild = getattr(execution, "guild", None)
        if guild is None:
            return

        action = getattr(execution, "action", None)
        rule = getattr(execution, "rule_name", None) or getattr(execution, "rule", None)
        content = getattr(execution, "content", None)
        channel_id = getattr(getattr(execution, "channel", None), "id", None)
        member = getattr(execution, "member", None)

        await self._log_embed_event(
            guild=guild,
            title="AutoMod Triggered",
            color=discord.Color.red(),
            event_type="automod_trigger",
            reason=f"rule={rule} action={action} content={content}",
            user_id=getattr(member, "id", None),
            channel_id=channel_id,
            target_id=getattr(member, "id", None),
        )

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        guild = entry.guild
        if guild is None:
            return

        mapping: dict[discord.AuditLogAction, tuple[str, str]] = {
            discord.AuditLogAction.kick: ("Kick", "kick"),
            discord.AuditLogAction.member_role_update: ("Role Change", "role_change"),
            discord.AuditLogAction.member_update: ("Member Update", "member_update"),
            discord.AuditLogAction.channel_create: ("Channel Created (Audit)", "channel_create_audit"),
            discord.AuditLogAction.channel_delete: ("Channel Deleted (Audit)", "channel_delete_audit"),
            discord.AuditLogAction.channel_update: ("Channel Updated (Audit)", "channel_update_audit"),
            discord.AuditLogAction.webhook_create: ("Webhook Created", "webhook_create"),
            discord.AuditLogAction.webhook_delete: ("Webhook Deleted", "webhook_delete"),
            discord.AuditLogAction.member_disconnect: ("Voice Disconnect", "voice_disconnect"),
            discord.AuditLogAction.member_move: ("Voice Move", "voice_move_audit"),
        }
        if entry.action not in mapping:
            return

        title, event_type = mapping[entry.action]
        target_id = getattr(entry.target, "id", None)
        await self._log_embed_event(
            guild=guild,
            title=title,
            color=discord.Color.dark_orange(),
            event_type=event_type,
            reason=entry.reason or "No reason provided",
            moderator_id=getattr(entry.user, "id", None),
            target_id=target_id,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ModerationAutomation(bot))
