from __future__ import annotations

from discord.ext import commands


FOLDER_COG_EXTENSIONS = (
    "music",
)


async def setup(bot: commands.Bot) -> None:
    loaded: list[str] = []
    try:
        for extension in FOLDER_COG_EXTENSIONS:
            full_name = f"{__name__}.{extension}"
            if full_name in bot.extensions:
                continue
            await bot.load_extension(full_name)
            loaded.append(full_name)
    except Exception:
        for extension in reversed(loaded):
            try:
                await bot.unload_extension(extension)
            except Exception:
                pass
        raise