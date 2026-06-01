from __future__ import annotations

import discord
from discord.ext import commands

from . import service


class StorageCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            service.ensure_server_storage(guild.id, guild.name)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        service.ensure_server_storage(guild.id, guild.name)

    # Public helpers for other cogs that prefer bot.get_cog("Storage").
    def ensure_server_storage(self, guild_id: int, guild_name: str):
        return service.ensure_server_storage(guild_id, guild_name)

    def get_server_setting(self, guild_id: int, key: str):
        return service.get_server_setting(guild_id, key)

    def set_server_setting(self, guild_id: int, guild_name: str, key: str, value: str) -> None:
        service.set_server_setting(guild_id, guild_name, key, value)

    def clear_server_setting(self, guild_id: int, guild_name: str, key: str) -> None:
        service.clear_server_setting(guild_id, guild_name, key)

    def add_server_log_event(self, **kwargs) -> None:
        service.add_server_log_event(**kwargs)

    def append_global_user_event(self, **kwargs) -> None:
        service.append_global_user_event(**kwargs)

    def get_server_user_record(self, guild_id: int, user_id: int):
        return service.get_server_user_record(guild_id, user_id)

    def get_server_summary(self, guild_id: int):
        return service.get_server_summary(guild_id)

    def get_global_user_record(self, user_id: int):
        return service.get_global_user_record(user_id)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(StorageCog(bot), override=True)
