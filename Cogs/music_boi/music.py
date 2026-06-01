from __future__ import annotations

import asyncio
import importlib
import os
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands


MAX_QUEUE_SIZE = max(1, int(os.getenv("MUSIC_MAX_QUEUE_SIZE", "50")))
TRACK_RESOLVE_TIMEOUT = max(5, int(os.getenv("MUSIC_RESOLVE_TIMEOUT", "25")))
STREAM_BUILD_TIMEOUT = max(5, int(os.getenv("MUSIC_STREAM_TIMEOUT", "30")))
IDLE_DISCONNECT_SECONDS = max(60, int(os.getenv("MUSIC_IDLE_DISCONNECT_SECONDS", "300")))


@dataclass(slots=True)
class QueueEntry:
    title: str
    lookup: str
    source: str
    requested_by: int
    duration: int | None = None
    webpage_url: str | None = None


@dataclass(slots=True)
class GuildMusicState:
    history: deque[QueueEntry] = field(default_factory=deque)
    queue: deque[QueueEntry] = field(default_factory=deque)
    current: QueueEntry | None = None
    pending_entry: QueueEntry | None = None
    suppress_history_once: bool = False
    suppress_loop_once: bool = False
    loop_current: bool = False
    text_channel_id: int | None = None
    status_message_id: int | None = None
    status_channel_id: int | None = None
    idle_disconnect_task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class MusicControlView(discord.ui.View):
    def __init__(self, cog: MusicBoi, guild_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.guild_id = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This panel only works inside a server.", ephemeral=True)
            return False

        voice_client = guild.voice_client
        if voice_client is None or voice_client.channel is None:
            await interaction.response.send_message("I am not connected to a voice channel right now.", ephemeral=True)
            return False

        if interaction.user.voice is None or interaction.user.voice.channel != voice_client.channel:
            await interaction.response.send_message("Join my current voice channel to use these music controls.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=0)
    async def back_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[MusicControlView],
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=False)
        message = await self.cog._go_back(self.guild_id)
        await interaction.followup.send(message, ephemeral=True)

    @discord.ui.button(label="Pause", style=discord.ButtonStyle.secondary, row=0)
    async def pause_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[MusicControlView],
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=False)
        message = await self.cog._pause_from_button(self.guild_id)
        await interaction.followup.send(message, ephemeral=True)

    @discord.ui.button(label="Play", style=discord.ButtonStyle.success, row=0)
    async def play_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[MusicControlView],
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=False)
        message = await self.cog._play_from_button(self.guild_id)
        await interaction.followup.send(message, ephemeral=True)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary, row=0)
    async def next_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[MusicControlView],
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=False)
        message = await self.cog._skip_from_button(self.guild_id)
        await interaction.followup.send(message, ephemeral=True)

    @discord.ui.button(label="Loop", style=discord.ButtonStyle.secondary, row=1)
    async def loop_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[MusicControlView],
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=False)
        message = await self.cog._toggle_loop(self.guild_id)
        await interaction.followup.send(message, ephemeral=True)


class MusicBoi(commands.Cog):
    STATUS_COLOR = discord.Color.from_rgb(168, 85, 247)

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.guild_states: dict[int, GuildMusicState] = {}
        self.ffmpeg_path = os.getenv("MUSIC_FFMPEG_PATH", "ffmpeg")
        self.spotify_client = self._build_spotify_client()

    def _build_spotify_client(self):
        client_id = os.getenv("SPOTIFY_CLIENT_ID")
        client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
        if not client_id or not client_secret:
            return None

        try:
            spotipy_module = importlib.import_module("spotipy")
            oauth_module = importlib.import_module("spotipy.oauth2")
        except ImportError:
            return None

        auth = oauth_module.SpotifyClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
        )
        return spotipy_module.Spotify(auth_manager=auth)

    def _get_state(self, guild_id: int) -> GuildMusicState:
        return self.guild_states.setdefault(guild_id, GuildMusicState())

    def _build_status_view(self, guild_id: int) -> MusicControlView:
        return MusicControlView(self, guild_id)

    @staticmethod
    def _is_url(value: str) -> bool:
        parsed = urlparse(value)
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    @staticmethod
    def _is_spotify_url(value: str) -> bool:
        return "open.spotify.com" in value

    @staticmethod
    def _is_youtube_url(value: str) -> bool:
        return "youtube.com" in value or "youtu.be" in value

    @staticmethod
    def _format_duration(duration: int | None) -> str:
        if duration is None or duration <= 0:
            return "live/unknown"
        minutes, seconds = divmod(duration, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"

    def _music_embed(self, title: str, description: str, color: discord.Color) -> discord.Embed:
        embed = discord.Embed(title=title, description=description, color=color)
        embed.set_footer(text="music_boi")
        return embed

    def _build_status_embed(
        self,
        guild: discord.Guild,
        state: GuildMusicState,
        *,
        status_text: str,
        voice_channel: discord.VoiceChannel | discord.StageChannel | None,
        notice: str | None = None,
    ) -> discord.Embed:
        embed = discord.Embed(
            title="music_boi",
            description=status_text,
            color=self.STATUS_COLOR,
            timestamp=discord.utils.utcnow(),
        )
        if self.bot.user is not None:
            embed.set_author(
                name=f"{self.bot.user.display_name} Music Panel",
                icon_url=self.bot.user.display_avatar.url,
            )
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)

        embed.add_field(
            name="Voice Channel",
            value=voice_channel.mention if voice_channel is not None else "Not connected",
            inline=False,
        )

        if state.current is not None:
            current = state.current
            current_lines = [
                f"**{current.title}**",
                f"Source: {current.source}",
                f"Duration: {self._format_duration(current.duration)}",
            ]
            if current.webpage_url:
                current_lines.append(f"Link: {current.webpage_url}")
            embed.add_field(name="Now Playing", value="\n".join(current_lines), inline=False)
        else:
            embed.add_field(name="Now Playing", value="Nothing is playing right now.", inline=False)

        if state.queue:
            queue_lines = []
            for index, entry in enumerate(list(state.queue)[:5], start=1):
                queue_lines.append(
                    f"`{index}.` {entry.title} ({self._format_duration(entry.duration)})"
                )
            if len(state.queue) > 5:
                queue_lines.append(f"...and {len(state.queue) - 5} more track(s)")
            embed.add_field(name="Up Next", value="\n".join(queue_lines), inline=False)
        else:
            embed.add_field(name="Up Next", value="Queue is empty.", inline=False)

        embed.add_field(name="Loop", value="On" if state.loop_current else "Off", inline=True)

        if notice:
            embed.add_field(name="Update", value=notice, inline=False)

        embed.set_footer(text="Purple music panel • updates when the song changes")
        return embed

    async def _clear_status_message(self, guild: discord.Guild) -> None:
        state = self._get_state(guild.id)
        if state.status_channel_id is None or state.status_message_id is None:
            return

        channel = guild.get_channel(state.status_channel_id)
        if isinstance(channel, discord.abc.Messageable):
            try:
                message = await channel.fetch_message(state.status_message_id)
                await message.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        state.status_channel_id = None
        state.status_message_id = None

    def _cancel_idle_disconnect(self, guild_id: int) -> None:
        state = self._get_state(guild_id)
        task = state.idle_disconnect_task
        if task is not None and not task.done():
            task.cancel()
        state.idle_disconnect_task = None

    def _schedule_idle_disconnect(self, guild: discord.Guild) -> None:
        state = self._get_state(guild.id)
        self._cancel_idle_disconnect(guild.id)

        async def idle_disconnect() -> None:
            try:
                await asyncio.sleep(IDLE_DISCONNECT_SECONDS)
                voice_client = guild.voice_client
                if voice_client is None:
                    return

                state = self._get_state(guild.id)
                if voice_client.is_playing() or voice_client.is_paused() or state.queue or state.pending_entry is not None:
                    return

                await self._disconnect_from_voice(guild, clear_queue=True)
            except asyncio.CancelledError:
                return

        state.idle_disconnect_task = self.bot.loop.create_task(idle_disconnect())

    @staticmethod
    def _has_human_listeners(channel: discord.VoiceChannel | discord.StageChannel | None) -> bool:
        if channel is None:
            return False
        return any(not member.bot for member in channel.members)

    async def _disconnect_from_voice(self, guild: discord.Guild, *, clear_queue: bool) -> None:
        state = self._get_state(guild.id)
        voice_client = guild.voice_client

        self._cancel_idle_disconnect(guild.id)
        if clear_queue:
            state.queue.clear()
            state.history.clear()
            state.current = None
            state.pending_entry = None
            state.suppress_history_once = False
            state.suppress_loop_once = False
            state.loop_current = False
        state.text_channel_id = None

        await self._clear_status_message(guild)

        if voice_client is not None:
            try:
                await voice_client.disconnect(force=True)
            except (discord.ClientException, AttributeError):
                pass

        await self._clear_status_message(guild)

    @staticmethod
    def _trim_history(state: GuildMusicState) -> None:
        while len(state.history) > 10:
            state.history.pop()

    async def _refresh_status_message(self, guild: discord.Guild, notice: str | None = None) -> None:
        state = self._get_state(guild.id)
        voice_client = guild.voice_client
        voice_channel = voice_client.channel if voice_client is not None else None
        if not isinstance(voice_channel, discord.abc.Messageable):
            return

        status_text = "Paused" if voice_client is not None and voice_client.is_paused() else "Playing"
        if state.current is None:
            status_text = "Waiting for tracks"

        embed = self._build_status_embed(
            guild,
            state,
            status_text=status_text,
            voice_channel=voice_channel,
            notice=notice,
        )
        view = self._build_status_view(guild.id)

        if state.status_channel_id != voice_channel.id or state.status_message_id is None:
            if state.status_channel_id is not None and state.status_message_id is not None:
                old_channel = guild.get_channel(state.status_channel_id)
                if isinstance(old_channel, discord.abc.Messageable):
                    try:
                        old_message = await old_channel.fetch_message(state.status_message_id)
                        await old_message.delete()
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass
            try:
                message = await voice_channel.send(embed=embed, view=view)
            except (discord.Forbidden, discord.HTTPException):
                state.status_channel_id = None
                state.status_message_id = None
                return
            state.status_channel_id = voice_channel.id
            state.status_message_id = message.id
            return

        try:
            message = await voice_channel.fetch_message(state.status_message_id)
            await message.edit(embed=embed, view=view)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            try:
                message = await voice_channel.send(embed=embed, view=view)
            except (discord.Forbidden, discord.HTTPException):
                state.status_channel_id = None
                state.status_message_id = None
                return
            state.status_channel_id = voice_channel.id
            state.status_message_id = message.id

    async def _pause_from_button(self, guild_id: int) -> str:
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.voice_client is None or not guild.voice_client.is_playing():
            return "Nothing is playing right now."
        guild.voice_client.pause()
        self._cancel_idle_disconnect(guild_id)
        await self._refresh_status_message(guild, "Playback paused.")
        return "Playback paused."

    async def _play_from_button(self, guild_id: int) -> str:
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.voice_client is None:
            return "I am not connected to a voice channel."

        state = self._get_state(guild_id)
        if guild.voice_client.is_paused():
            guild.voice_client.resume()
            self._cancel_idle_disconnect(guild_id)
            await self._refresh_status_message(guild, "Playback resumed.")
            return "Playback resumed."

        if not guild.voice_client.is_playing() and (state.pending_entry is not None or state.queue):
            self._cancel_idle_disconnect(guild_id)
            await self._refresh_status_message(guild, "Resuming queue playback.")
            await self._play_next(guild)
            return "Resuming queue playback."

        return "Nothing is paused or queued right now."

    async def _skip_from_button(self, guild_id: int) -> str:
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.voice_client is None or not guild.voice_client.is_playing():
            return "Nothing is playing right now."
        state = self._get_state(guild_id)
        state.suppress_loop_once = True
        guild.voice_client.stop()
        await self._refresh_status_message(guild, "Skipped the current track.")
        return "Skipped the current track."

    async def _toggle_loop(self, guild_id: int) -> str:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return "I am not connected to a voice channel."

        state = self._get_state(guild_id)
        state.loop_current = not state.loop_current
        if not state.loop_current:
            state.suppress_loop_once = False

        status = "enabled" if state.loop_current else "disabled"
        await self._refresh_status_message(guild, f"Loop {status}.")
        return f"Loop {status}."

    async def _go_back(self, guild_id: int) -> str:
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.voice_client is None:
            return "I am not connected to a voice channel."

        state = self._get_state(guild_id)
        previous = state.history.popleft() if state.history else None
        if previous is None:
            if state.current is None:
                return "There is no previous track to go back to."
            previous = state.current

        if state.current is not None and previous is not state.current:
            state.queue.appendleft(state.current)

        state.pending_entry = previous
        state.suppress_history_once = True

        if guild.voice_client.is_playing() or guild.voice_client.is_paused():
            guild.voice_client.stop()
        else:
            self._cancel_idle_disconnect(guild_id)
            await self._play_next(guild)

        await self._refresh_status_message(guild, f"Going back to {previous.title}.")
        return f"Going back to {previous.title}."

    @staticmethod
    def _missing_voice_dependencies() -> list[str]:
        missing: list[str] = []
        for module_name in ("nacl", "davey"):
            try:
                importlib.import_module(module_name)
            except ImportError:
                missing.append(module_name)
        return missing

    async def _ensure_voice_client(self, interaction: discord.Interaction) -> discord.VoiceClient | None:
        guild = interaction.guild
        if guild is None:
            await self._send_response(interaction, "This command can only be used in a server.", ephemeral=True)
            return None

        if not isinstance(interaction.user, discord.Member) or interaction.user.voice is None:
            await self._send_response(interaction, "Join a voice channel first.", ephemeral=True)
            return None

        voice_channel = interaction.user.voice.channel
        if voice_channel is None:
            await self._send_response(interaction, "Join a voice channel first.", ephemeral=True)
            return None

        missing_voice_dependencies = self._missing_voice_dependencies()
        if missing_voice_dependencies:
            await self._send_response(
                interaction,
                "Voice support is not installed yet. Missing: "
                + ", ".join(missing_voice_dependencies)
                + ". Install the packages from requirements.txt, then restart the bot.",
                ephemeral=True,
            )
            return None

        voice_client = guild.voice_client
        if voice_client is None:
            try:
                voice_client = await voice_channel.connect()
            except discord.ClientException:
                voice_client = guild.voice_client
            except Exception as exc:
                message = str(exc)
                if "library needed in order to use voice" in message.lower():
                    await self._send_response(
                        interaction,
                        "Voice support libraries changed. Stop the bot completely, start it again, and then retry the music command.",
                        ephemeral=True,
                    )
                    return None
                await self._send_response(interaction, f"I could not join that voice channel: {exc}", ephemeral=True)
                return None
        elif voice_client.channel != voice_channel:
            await voice_client.move_to(voice_channel)

        return voice_client

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild
        voice_client = guild.voice_client
        bot_user = self.bot.user

        if bot_user is not None and member.id == bot_user.id:
            if voice_client is None:
                self._cancel_idle_disconnect(guild.id)
                await self._clear_status_message(guild)
            return

        if voice_client is None or voice_client.channel is None:
            return

        watched_channel = voice_client.channel
        if before.channel != watched_channel and after.channel != watched_channel:
            return

        if self._has_human_listeners(watched_channel):
            return

        await self._disconnect_from_voice(guild, clear_queue=True)

    async def _send_response(
        self,
        interaction: discord.Interaction,
        content: str | None = None,
        *,
        embed: discord.Embed | None = None,
        ephemeral: bool = False,
    ) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(content=content, embed=embed, ephemeral=ephemeral)
            return
        await interaction.response.send_message(content=content, embed=embed, ephemeral=ephemeral)

    async def _edit_deferred_response(
        self,
        interaction: discord.Interaction,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
    ) -> None:
        try:
            await interaction.edit_original_response(content=content, embed=embed)
        except (discord.NotFound, discord.HTTPException):
            await interaction.followup.send(content=content, embed=embed, ephemeral=True)

    def _make_ydl(self, **overrides: Any) -> Any:
        try:
            yt_dlp_module = importlib.import_module("yt_dlp")
        except ImportError as exc:
            raise RuntimeError("yt-dlp is not installed. Install the packages from requirements.txt first.")
        
        options = {
            "format": "bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "default_search": "ytsearch",
            "extract_flat": False,
            "noplaylist": True,
            "playlist_items": "1",
            "source_address": "0.0.0.0",
        }
        options.update(overrides)
        return yt_dlp_module.YoutubeDL(options)

    def _extract_entries_from_info(
        self,
        info: dict[str, Any],
        *,
        lookup_value: str,
        source_name: str,
        requested_by: int,
    ) -> list[QueueEntry]:
        entries: list[QueueEntry] = []
        raw_entries = info.get("entries")
        if raw_entries:
            for raw_entry in raw_entries:
                if not raw_entry:
                    continue
                title = str(raw_entry.get("title") or "Unknown track")
                webpage_url = raw_entry.get("webpage_url") or raw_entry.get("url") or lookup_value
                entries.append(
                    QueueEntry(
                        title=title,
                        lookup=str(webpage_url),
                        source=source_name,
                        requested_by=requested_by,
                        duration=raw_entry.get("duration"),
                        webpage_url=raw_entry.get("webpage_url") or raw_entry.get("url"),
                    )
                )
        else:
            title = str(info.get("title") or "Unknown track")
            webpage_url = info.get("webpage_url") or info.get("original_url") or lookup_value
            entries.append(
                QueueEntry(
                    title=title,
                    lookup=str(webpage_url),
                    source=source_name,
                    requested_by=requested_by,
                    duration=info.get("duration"),
                    webpage_url=info.get("webpage_url") or info.get("original_url"),
                )
            )
        return entries[:MAX_QUEUE_SIZE]

    async def _resolve_youtube_or_search(self, query: str, requested_by: int) -> list[QueueEntry]:
        lookup = query if self._is_url(query) else f"ytsearch1:{query}"
        info = await asyncio.to_thread(self._make_ydl().extract_info, lookup, False)
        source_name = "youtube" if self._is_youtube_url(query) else "search"
        return self._extract_entries_from_info(
            info,
            lookup_value=query,
            source_name=source_name,
            requested_by=requested_by,
        )

    async def _resolve_generic_url(self, url: str, requested_by: int) -> list[QueueEntry]:
        info = await asyncio.to_thread(self._make_ydl().extract_info, url, False)
        title = str(info.get("title") or info.get("webpage_url_basename") or url)
        uploader = str(info.get("uploader") or "").strip()
        search_query = f"{title} {uploader}".strip()
        return [
            QueueEntry(
                title=title,
                lookup=search_query,
                source="generic-url",
                requested_by=requested_by,
                duration=info.get("duration"),
                webpage_url=url,
            )
        ]

    async def _spotify_track_queries(self, spotify_url: str) -> list[QueueEntry]:
        if self.spotify_client is None:
            raise RuntimeError(
                "Spotify support needs SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET in Info Folder/.env."
            )

        if "/track/" in spotify_url:
            track = await asyncio.to_thread(self.spotify_client.track, spotify_url)
            return [self._spotify_track_to_entry(track)]

        if "/album/" in spotify_url:
            album = await asyncio.to_thread(self.spotify_client.album, spotify_url)
            items = album.get("tracks", {}).get("items", [])
            return [self._spotify_track_to_entry(track) for track in items[:MAX_QUEUE_SIZE]]

        if "/playlist/" in spotify_url:
            playlist = await asyncio.to_thread(self.spotify_client.playlist_items, spotify_url)
            items = playlist.get("items", [])
            entries: list[QueueEntry] = []
            for item in items[:MAX_QUEUE_SIZE]:
                track = item.get("track")
                if not isinstance(track, dict):
                    continue
                entries.append(self._spotify_track_to_entry(track))
            return entries

        raise RuntimeError("Spotify link type not supported yet. Use a track, album, or playlist URL.")

    def _spotify_track_to_entry(self, track: dict[str, Any]) -> QueueEntry:
        artists = ", ".join(artist.get("name", "") for artist in track.get("artists", [])) or "Unknown Artist"
        title = str(track.get("name") or "Unknown track")
        duration_ms = track.get("duration_ms")
        duration = int(duration_ms / 1000) if isinstance(duration_ms, int) else None
        lookup = f"{title} {artists} audio"
        return QueueEntry(
            title=f"{title} - {artists}",
            lookup=lookup,
            source="spotify",
            requested_by=0,
            duration=duration,
            webpage_url=track.get("external_urls", {}).get("spotify"),
        )

    async def _resolve_tracks(self, query: str, requested_by: int) -> list[QueueEntry]:
        if self._is_spotify_url(query):
            entries = await self._spotify_track_queries(query)
            for entry in entries:
                entry.requested_by = requested_by
            return entries
        if self._is_youtube_url(query) or not self._is_url(query):
            return await self._resolve_youtube_or_search(query, requested_by)
        return await self._resolve_generic_url(query, requested_by)

    async def _build_audio_source(self, entry: QueueEntry) -> discord.AudioSource:
        lookup = entry.lookup if self._is_url(entry.lookup) else f"ytsearch1:{entry.lookup}"
        info = await asyncio.to_thread(self._make_ydl(noplaylist=True).extract_info, lookup, False)
        if info.get("entries"):
            first = next((item for item in info["entries"] if item), None)
            if first is None:
                raise RuntimeError("No playable result was found for that track.")
            info = first

        stream_url = info.get("url")
        if not stream_url:
            raise RuntimeError("I could not extract an audio stream for that track.")

        return discord.FFmpegOpusAudio(
            stream_url,
            executable=self.ffmpeg_path,
            before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
            options="-vn",
        )

    async def _play_next(self, guild: discord.Guild) -> None:
        state = self._get_state(guild.id)
        while True:
            async with state.lock:
                voice_client = guild.voice_client
                if voice_client is None:
                    state.current = None
                    self._cancel_idle_disconnect(guild.id)
                    return

                next_entry: QueueEntry | None = None
                if state.current is not None:
                    current_entry = state.current
                    if state.loop_current and not state.suppress_loop_once:
                        next_entry = current_entry
                    else:
                        if state.suppress_history_once:
                            state.suppress_history_once = False
                        else:
                            state.history.appendleft(current_entry)
                            self._trim_history(state)

                        state.suppress_loop_once = False
                        state.current = None

                        if state.pending_entry is not None:
                            next_entry = state.pending_entry
                            state.pending_entry = None
                        elif state.queue:
                            next_entry = state.queue.popleft()
                            self._cancel_idle_disconnect(guild.id)
                        else:
                            self._schedule_idle_disconnect(guild)
                            await self._refresh_status_message(guild, "Queue finished. Add another song with /play.")
                            return
                elif state.pending_entry is not None:
                    next_entry = state.pending_entry
                    state.pending_entry = None
                elif state.queue:
                    next_entry = state.queue.popleft()
                    self._cancel_idle_disconnect(guild.id)
                else:
                    self._schedule_idle_disconnect(guild)
                    await self._refresh_status_message(guild, "Queue finished. Add another song with /play.")
                    return

            try:
                source = await asyncio.wait_for(
                    self._build_audio_source(next_entry),
                    timeout=STREAM_BUILD_TIMEOUT,
                )
            except asyncio.TimeoutError:
                state.current = None
                await self._refresh_status_message(
                    guild,
                    f"Playback setup timed out for {next_entry.title}.",
                )
                continue
            except Exception as exc:
                state.current = None
                await self._refresh_status_message(guild, f"Playback error for {next_entry.title}: {exc}")
                continue

            async with state.lock:
                voice_client = guild.voice_client
                if voice_client is None:
                    state.current = None
                    self._cancel_idle_disconnect(guild.id)
                    return

                state.current = next_entry

                def after_playback(error: Exception | None) -> None:
                    if error:
                        print(f"music_boi playback error: {error}")
                    future = asyncio.run_coroutine_threadsafe(self._play_next(guild), self.bot.loop)
                    try:
                        future.result()
                    except Exception as exc:
                        print(f"music_boi queue advance error: {exc}")

                voice_client.play(source, after=after_playback)

            await self._refresh_status_message(guild, f"Now playing: {next_entry.title}")
            return

    @app_commands.command(name="play", description="Play music in your voice channel from YouTube, Spotify, or other links.")
    @app_commands.describe(query="Song name or a music link")
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        voice_client = await self._ensure_voice_client(interaction)
        if voice_client is None or interaction.guild is None:
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        state = self._get_state(interaction.guild.id)
        state.text_channel_id = interaction.channel_id
        self._cancel_idle_disconnect(interaction.guild.id)

        await self._edit_deferred_response(
            interaction,
            embed=self._music_embed(
                "Looking Up Track",
                "Resolving your song and preparing playback...",
                self.STATUS_COLOR,
            ),
        )

        try:
            entries = await asyncio.wait_for(
                self._resolve_tracks(query, interaction.user.id),
                timeout=TRACK_RESOLVE_TIMEOUT,
            )
        except asyncio.TimeoutError:
            await self._edit_deferred_response(
                interaction,
                embed=self._music_embed(
                    "Play Timed Out",
                    "Track lookup took too long. Try a more direct YouTube link or a shorter search.",
                    discord.Color.orange(),
                ),
            )
            return
        except Exception as exc:
            await self._edit_deferred_response(
                interaction,
                embed=self._music_embed("Play Failed", str(exc), discord.Color.red()),
            )
            return

        if not entries:
            await self._edit_deferred_response(
                interaction,
                embed=self._music_embed("Nothing Found", "I could not find anything playable for that input.", discord.Color.red()),
            )
            return

        available_space = max(0, MAX_QUEUE_SIZE - len(state.queue) - (1 if state.current else 0))
        if available_space <= 0:
            await self._edit_deferred_response(
                interaction,
                embed=self._music_embed("Queue Full", f"The queue is already at the limit of {MAX_QUEUE_SIZE} tracks.", discord.Color.orange()),
            )
            return

        accepted_entries = entries[:available_space]
        state.queue.extend(accepted_entries)

        summary = accepted_entries[0].title if len(accepted_entries) == 1 else f"{len(accepted_entries)} tracks queued"
        await self._edit_deferred_response(
            interaction,
            embed=self._music_embed(
                "Queued",
                f"{summary}\nVoice channel: {voice_client.channel.mention if voice_client.channel else 'unknown'}",
                discord.Color.green(),
            ),
        )

        if not voice_client.is_playing() and not voice_client.is_paused() and state.current is None:
            await self._edit_deferred_response(
                interaction,
                embed=self._music_embed(
                    "Preparing Playback",
                    f"Queued {summary}. Building the audio stream now...",
                    self.STATUS_COLOR,
                ),
            )

        await self._refresh_status_message(
            interaction.guild,
            f"Queued {accepted_entries[0].title}" if len(accepted_entries) == 1 else f"Queued {len(accepted_entries)} tracks",
        )

        if not voice_client.is_playing() and not voice_client.is_paused() and state.current is None:
            await self._play_next(interaction.guild)

    @app_commands.command(name="skip", description="Skip the current track.")
    async def skip(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or guild.voice_client is None or not guild.voice_client.is_playing():
            await self._send_response(interaction, embed=self._music_embed("Skip", "Nothing is playing right now.", discord.Color.orange()), ephemeral=True)
            return
        state = self._get_state(guild.id)
        state.suppress_loop_once = True
        guild.voice_client.stop()
        await self._refresh_status_message(guild, "Skipped the current track.")
        await self._send_response(interaction, embed=self._music_embed("Skip", "Skipped the current track.", discord.Color.orange()))

    @app_commands.command(name="pause", description="Pause the current track.")
    async def pause(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or guild.voice_client is None or not guild.voice_client.is_playing():
            await self._send_response(interaction, embed=self._music_embed("Pause", "Nothing is playing right now.", discord.Color.orange()), ephemeral=True)
            return
        guild.voice_client.pause()
        self._cancel_idle_disconnect(guild.id)
        await self._refresh_status_message(guild, "Playback paused.")
        await self._send_response(interaction, embed=self._music_embed("Pause", "Playback paused.", discord.Color.orange()))

    @app_commands.command(name="resume", description="Resume the current track.")
    async def resume(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or guild.voice_client is None or not guild.voice_client.is_paused():
            await self._send_response(interaction, embed=self._music_embed("Resume", "Nothing is paused right now.", discord.Color.orange()), ephemeral=True)
            return
        guild.voice_client.resume()
        self._cancel_idle_disconnect(guild.id)
        await self._refresh_status_message(guild, "Playback resumed.")
        await self._send_response(interaction, embed=self._music_embed("Resume", "Playback resumed.", discord.Color.green()))

    @app_commands.command(name="stop", description="Stop playback and clear the queue.")
    async def stop(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            await self._send_response(interaction, "This command can only be used in a server.", ephemeral=True)
            return
        state = self._get_state(guild.id)
        state.queue.clear()
        state.current = None
        state.pending_entry = None
        self._schedule_idle_disconnect(guild)
        if guild.voice_client is not None:
            guild.voice_client.stop()
        await self._refresh_status_message(guild, "Playback stopped and the queue was cleared.")
        await self._send_response(interaction, embed=self._music_embed("Stop", "Playback stopped and the queue was cleared.", discord.Color.red()))

    @app_commands.command(name="leave", description="Disconnect the bot from the voice channel.")
    async def leave(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or guild.voice_client is None:
            await self._send_response(interaction, embed=self._music_embed("Leave", "I am not connected to a voice channel.", discord.Color.orange()), ephemeral=True)
            return
        await self._disconnect_from_voice(guild, clear_queue=True)
        await self._send_response(interaction, embed=self._music_embed("Leave", "Disconnected from voice chat.", discord.Color.red()))

    @app_commands.command(name="loop", description="Toggle looping the current track.")
    async def loop(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or guild.voice_client is None:
            await self._send_response(interaction, embed=self._music_embed("Loop", "I am not connected to a voice channel.", discord.Color.orange()), ephemeral=True)
            return

        state = self._get_state(guild.id)
        state.loop_current = not state.loop_current
        if not state.loop_current:
            state.suppress_loop_once = False

        status = "enabled" if state.loop_current else "disabled"
        await self._refresh_status_message(guild, f"Loop {status}.")
        await self._send_response(interaction, embed=self._music_embed("Loop", f"Loop {status}.", discord.Color.green() if state.loop_current else discord.Color.orange()))

    @app_commands.command(name="queue", description="Show the current music queue.")
    async def queue(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            await self._send_response(interaction, "This command can only be used in a server.", ephemeral=True)
            return
        state = self._get_state(guild.id)
        lines: list[str] = []
        if state.current is not None:
            lines.append(f"**Now:** {state.current.title} ({self._format_duration(state.current.duration)})")
        if state.queue:
            for index, entry in enumerate(list(state.queue)[:10], start=1):
                lines.append(f"`{index}.` {entry.title} ({self._format_duration(entry.duration)})")
        if not lines:
            lines.append("The queue is empty.")
        await self._send_response(interaction, embed=self._music_embed("Music Queue", "\n".join(lines), discord.Color.blurple()))

    @app_commands.command(name="nowplaying", description="Show the current playing track.")
    async def now_playing(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            await self._send_response(interaction, "This command can only be used in a server.", ephemeral=True)
            return
        state = self._get_state(guild.id)
        if state.current is None:
            await self._send_response(interaction, embed=self._music_embed("Now Playing", "Nothing is playing right now.", discord.Color.orange()), ephemeral=True)
            return
        await self._send_response(
            interaction,
            embed=self._music_embed(
                "Now Playing",
                f"**{state.current.title}**\nSource: {state.current.source}\nDuration: {self._format_duration(state.current.duration)}",
                discord.Color.blurple(),
            ),
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MusicBoi(bot))