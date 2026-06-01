import os
import json
import asyncio
import hashlib
import shutil
import sqlite3
import sys
import stat
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import dotenv_values

from Cogs.Storage.service import ensure_server_storage


ROOT_DIR = Path(__file__).parent
INFO_DIR = ROOT_DIR / "Info Folder"
TEST_ROOT_DIR = ROOT_DIR / "test"
TEST_RUN_DB_PATH = TEST_ROOT_DIR / "testrun.db"
PRIMARY_ENV_PATH = INFO_DIR / ".env"
LEGACY_ENV_PATH = ROOT_DIR / ".env"

def load_env_non_empty(path: Path) -> None:
	if not path.exists():
		return
	for key, value in dotenv_values(path).items():
		if value is None:
			continue
		trimmed = value.strip()
		if trimmed == "":
			continue
		os.environ[key] = trimmed


# Load environment from the new layout first; fallback keeps older setups working.
load_env_non_empty(PRIMARY_ENV_PATH)
load_env_non_empty(LEGACY_ENV_PATH)


def get_required_env(*keys: str) -> str:
	for key in keys:
		value = os.getenv(key)
		if value:
			return value
	joined = ", ".join(keys)
	raise RuntimeError(
		"Missing bot token. Add one of these variables to Info Folder/.env: "
		f"{joined}"
	)


TOKEN = get_required_env("DISCORD_TOKEN", "discord_token")
PREFIX = os.getenv("BOT_PREFIX", "!")
GUILD_ID_RAW = os.getenv("GUILD_ID")
SYNC_MODE = os.getenv("SYNC_MODE", "none").strip().lower()
SYNC_ON_STARTUP_RAW = os.getenv("SYNC_ON_STARTUP", "false").strip().lower()

STARTUP_NAME = os.getenv("STARTUP_NAME", "SleepCast")
SEPARATOR_CHAR = (os.getenv("SEPARATOR_CHAR", "=") or "=")[0]
SEPARATOR_WIDTH_RAW = os.getenv("SEPARATOR_WIDTH", "72")
STARTUP_LINE_DELAY_RAW = os.getenv("STARTUP_LINE_DELAY", "0.15")

try:
	SEPARATOR_WIDTH = max(40, int(SEPARATOR_WIDTH_RAW))
except ValueError:
	SEPARATOR_WIDTH = 72

try:
	STARTUP_LINE_DELAY = max(0.0, float(STARTUP_LINE_DELAY_RAW))
except ValueError:
	STARTUP_LINE_DELAY = 0.15

if GUILD_ID_RAW:
	try:
		GUILD_ID = int(GUILD_ID_RAW)
	except ValueError as exc:
		raise RuntimeError("GUILD_ID must be a valid integer.") from exc
else:
	GUILD_ID = None

if SYNC_MODE not in {"none", "global", "guild"}:
	SYNC_MODE = "none"

SYNC_ON_STARTUP = SYNC_ON_STARTUP_RAW in {"1", "true", "yes", "on"}

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intents, help_command=None)
bot.remove_command("help")
COG_RESULTS: list[dict[str, Any]] = []
TEST_SYNC_RESULTS: list[dict[str, Any]] = []
TEST_COG_RESULTS: list[dict[str, Any]] = []
SYNCED_COMMANDS = 0
SYNC_SCOPE = "global"
STARTUP_PRINTED = False
SERVER_BOOT_RESULTS: list[dict[str, Any]] = []

ANSI_RESET = "\033[0m"
ANSI_GREEN = "\033[92m"
ANSI_RED = "\033[91m"
ANSI_CYAN = "\033[96m"
ANSI_YELLOW = "\033[93m"
ANSI_ORANGE = "\033[38;5;208m"


def colorize(text: str, color: str) -> str:
	if os.getenv("NO_COLOR"):
		return text
	return f"{color}{text}{ANSI_RESET}"


def utc_now_iso() -> str:
	return datetime.now(timezone.utc).isoformat()


async def startup_print_line(text: str = "") -> None:
	print(text)
	if STARTUP_LINE_DELAY > 0:
		await asyncio.sleep(STARTUP_LINE_DELAY)


async def startup_spinner(label: str, steps: int = 10, delay: float = 0.08) -> None:
	frames = ("|", "/", "-", "\\")
	for index in range(steps):
		frame = frames[index % len(frames)]
		print(f"\r{label} {frame}", end="", flush=True)
		await asyncio.sleep(delay)
	print(f"\r{label} done", flush=True)


def should_skip_copy(path: Path) -> bool:
	return path.name == "__pycache__"


def file_hash(path: Path) -> str:
	hasher = hashlib.sha256()
	with path.open("rb") as f:
		for chunk in iter(lambda: f.read(65536), b""):
			hasher.update(chunk)
	return hasher.hexdigest()


def path_signature(path: Path) -> list[tuple[str, str]]:
	if not path.exists():
		return []
	if path.is_file():
		return [(path.name, file_hash(path))]

	signature: list[tuple[str, str]] = []
	for child in sorted(path.rglob("*")):
		if child.is_dir() or should_skip_copy(child):
			continue
		rel = child.relative_to(path).as_posix()
		signature.append((rel, file_hash(child)))
	return signature


def remove_tree_resilient(target: Path) -> None:
	def handle_remove_error(func: Any, path_str: str, exc_info: tuple[type[BaseException], BaseException, Any]) -> None:
		exc = exc_info[1]
		if isinstance(exc, PermissionError):
			try:
				os.chmod(path_str, stat.S_IWRITE)
			except OSError:
				pass
			func(path_str)
			return
		raise exc

	shutil.rmtree(target, onerror=handle_remove_error)


def sync_test_cogs(source_cogs_root: Path, test_cogs_root: Path) -> list[dict[str, str]]:
	results: list[dict[str, str]] = []
	test_cogs_root.mkdir(parents=True, exist_ok=True)

	for source in sorted(source_cogs_root.iterdir()):
		if should_skip_copy(source):
			continue

		target = test_cogs_root / source.name
		status = "accepted"
		action = "unchanged"

		if not target.exists():
			status = "accepted"
			action = "cloning"
			if source.is_dir():
				shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
			else:
				shutil.copy2(source, target)
		elif path_signature(source) != path_signature(target):
			status = "updating"
			action = "code changed"
			if target.is_dir() and source.is_dir():
				remove_tree_resilient(target)
				shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
			elif target.is_file() and source.is_file():
				shutil.copy2(source, target)
			else:
				if target.is_dir():
					remove_tree_resilient(target)
				else:
					target.unlink(missing_ok=True)
				if source.is_dir():
					shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
				else:
					shutil.copy2(source, target)

		kind = "folder" if source.is_dir() else "plain"
		name = f"Cogs.{source.stem if source.is_file() else source.name}"
		results.append(
			{
				"name": f"{name} ({kind})",
				"status": status,
				"details": action,
			}
		)

	return results


def ensure_test_run_db() -> None:
	TEST_ROOT_DIR.mkdir(parents=True, exist_ok=True)
	with sqlite3.connect(TEST_RUN_DB_PATH) as conn:
		conn.execute(
			"""
			CREATE TABLE IF NOT EXISTS test_runs (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				started_utc TEXT NOT NULL
			)
			"""
		)
		conn.execute(
			"""
			CREATE TABLE IF NOT EXISTS commands (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				run_id INTEGER NOT NULL,
				cog_name TEXT NOT NULL,
				command_name TEXT NOT NULL,
				description TEXT,
				time_took_to_run REAL,
				activity TEXT NOT NULL,
				error TEXT,
				FOREIGN KEY(run_id) REFERENCES test_runs(id)
			)
			"""
		)
		conn.execute(
			"""
			CREATE TABLE IF NOT EXISTS events (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				run_id INTEGER NOT NULL,
				cog_name TEXT NOT NULL,
				event_name TEXT NOT NULL,
				description TEXT,
				activity TEXT NOT NULL,
				reason_for_fail TEXT,
				FOREIGN KEY(run_id) REFERENCES test_runs(id)
			)
			"""
		)
		conn.commit()


def create_test_run() -> int:
	ensure_test_run_db()
	with sqlite3.connect(TEST_RUN_DB_PATH) as conn:
		cursor = conn.execute(
			"INSERT INTO test_runs (started_utc) VALUES (?)",
			(utc_now_iso(),),
		)
		conn.commit()
		return int(cursor.lastrowid)


def write_test_sync_results(run_id: int, results: list[dict[str, str]]) -> None:
	return None


def write_test_cog_result(
	run_id: int,
	name: str,
	status: str,
	reason: str | None,
	commands_list: list[tuple[str, str, float, str, str | None]],
	listeners_list: list[tuple[str, str, str, str | None]],
) -> None:
	ensure_test_run_db()
	with sqlite3.connect(TEST_RUN_DB_PATH) as conn:
		if not commands_list:
			conn.execute(
				"""
				INSERT INTO commands (
					run_id,
					cog_name,
					command_name,
					description,
					time_took_to_run,
					activity,
					error
				)
				VALUES (?, ?, ?, ?, ?, ?, ?)
				""",
				(
					run_id,
					name,
					"no_commands_discovered",
					"No commands were found during startup smoke test.",
					None,
					"failed" if status == "denied" else "passed",
					reason,
				),
			)
		for command_name, description, time_took_to_run, activity, error in commands_list:
			conn.execute(
				"""
				INSERT INTO commands (
					run_id,
					cog_name,
					command_name,
					description,
					time_took_to_run,
					activity,
					error
				)
				VALUES (?, ?, ?, ?, ?, ?, ?)
				""",
				(
					run_id,
					name,
					command_name,
					description,
					time_took_to_run,
					activity,
					error,
				),
			)

		if not listeners_list:
			conn.execute(
				"""
				INSERT INTO events (
					run_id,
					cog_name,
					event_name,
					description,
					activity,
					reason_for_fail
				)
				VALUES (?, ?, ?, ?, ?, ?)
				""",
				(
					run_id,
					name,
					"no_events_discovered",
					"No events were found during startup smoke test.",
					"failed" if status == "denied" else "passed",
					reason,
				),
			)
		for event_name, description, activity, reason_for_fail in listeners_list:
			conn.execute(
				"""
				INSERT INTO events (
					run_id,
					cog_name,
					event_name,
					description,
					activity,
					reason_for_fail
				)
				VALUES (?, ?, ?, ?, ?, ?)
				""",
				(
					run_id,
					name,
					event_name,
					description,
					activity,
					reason_for_fail,
				),
			)
		conn.commit()


def discover_extensions(project_root: Path, cogs_root: Path) -> list[dict[str, str]]:
	extensions: list[dict[str, str]] = []
	if not cogs_root.exists():
		return extensions

	# Folder cogs: Cogs/<Folder>/__init__.py with async setup(...)
	for child in sorted(cogs_root.iterdir()):
		if not child.is_dir() or child.name.startswith("_"):
			continue

		init_file = child / "__init__.py"
		if not init_file.exists():
			continue

		try:
			module_text = init_file.read_text(encoding="utf-8")
		except OSError:
			continue
		if "async def setup(" not in module_text:
			continue

		module_name = ".".join(child.relative_to(project_root).parts)
		extensions.append(
			{
				"module": module_name,
				"name": module_name,
				"kind": "folder",
			}
		)

	# Plain cogs: Cogs/<file>.py with async setup(...)
	for py_file in sorted(cogs_root.glob("*.py")):
		if py_file.name == "__init__.py" or py_file.name.startswith("_"):
			continue

		try:
			module_text = py_file.read_text(encoding="utf-8")
		except OSError:
			continue
		if "async def setup(" not in module_text:
			continue

		module_name = ".".join(py_file.relative_to(project_root).with_suffix("").parts)
		extensions.append(
			{
				"module": module_name,
				"name": module_name,
				"kind": "plain",
			}
		)

	return extensions


async def run_test_extension_smoke(
	test_root: Path,
	extension: str,
) -> tuple[list[tuple[str, str, float, str, str | None]], list[tuple[str, str, str, str | None]]]:
	# Smoke test loads extension in an isolated test bot using only the test folder path.
	temp_intents = discord.Intents.default()
	temp_bot = commands.Bot(command_prefix="!", intents=temp_intents, help_command=None)
	temp_bot.remove_command("help")

	if str(test_root) not in sys.path:
		sys.path.insert(0, str(test_root))

	try:
		started = perf_counter()
		await temp_bot.load_extension(extension)
		elapsed = perf_counter() - started
		commands_list: list[tuple[str, str, float, str, str | None]] = []
		for command in temp_bot.commands:
			description = command.help or command.brief or command.description or "No description"
			commands_list.append((command.qualified_name, description, elapsed, "passed", None))
		for command in temp_bot.tree.get_commands():
			description = getattr(command, "description", None) or "No description"
			commands_list.append((command.qualified_name, description, elapsed, "passed", None))

		listeners_map: dict[str, tuple[str, str, str | None]] = {}
		for cog in temp_bot.cogs.values():
			for listener in cog.get_listeners():
				if isinstance(listener, tuple) and listener:
					listener_name = str(listener[0])
					listener_func = listener[1] if len(listener) > 1 else None
					description = getattr(listener_func, "__doc__", None) or "Listener discovered during startup smoke test."
				else:
					listener_name = str(listener)
					description = "Listener discovered during startup smoke test."
				listeners_map[listener_name] = (description, "passed", None)
		listeners_list = [
			(listener_name, info[0], info[1], info[2])
			for listener_name, info in sorted(listeners_map.items())
		]
		await temp_bot.close()
		return commands_list, listeners_list
	finally:
		if str(test_root) in sys.path:
			sys.path.remove(str(test_root))


def explain_cog_error(err: Exception) -> tuple[str, list[str]]:
	if isinstance(err, commands.NoEntryPointError):
		return (
			"Missing setup entrypoint.",
			[
				"Add: async def setup(bot): await bot.add_cog(YourCog(bot))",
				"Check that the setup function is defined at module level.",
			],
		)

	if isinstance(err, commands.ExtensionNotFound):
		return (
			"Extension module could not be found.",
			[
				"Check the file name and folder path under Cogs/.",
				"For subfolders, ensure imports are valid and path case matches.",
			],
		)

	if isinstance(err, commands.ExtensionAlreadyLoaded):
		return (
			"Extension is already loaded.",
			[
				"Remove duplicate load calls.",
				"Ensure the same module is not imported with two paths.",
			],
		)

	if isinstance(err, commands.ExtensionFailed):
		cause = getattr(err, "original", err)
		if isinstance(cause, ModuleNotFoundError):
			return (
				f"Missing import: {cause}",
				[
					"Install the missing package with pip.",
					"If using subfolders, add __init__.py in each folder.",
					"Check import paths inside the cog module.",
				],
			)
		if isinstance(cause, (SyntaxError, IndentationError)):
			return (
				f"Syntax problem: {cause}",
				[
					"Open the file and fix syntax/indentation near the error line.",
					"Make sure tabs/spaces are consistent in that file.",
				],
			)
		return (
			f"Extension crashed while loading: {cause}",
			[
				"Read the traceback shown above this report.",
				"Verify cog class names, imports, and setup() implementation.",
			],
		)

	return (
		str(err),
		[
			"Check traceback and fix the first error in the failing cog.",
			"Confirm dependencies are installed in this Python environment.",
		],
	)


def read_json_safe(path: Path) -> dict[str, Any] | None:
	if not path.exists():
		return None
	try:
		with path.open("r", encoding="utf-8") as f:
			payload = json.load(f)
		if not isinstance(payload, dict):
			return None
		return payload
	except (OSError, json.JSONDecodeError, TypeError):
		return None


def get_server_storage_status(guild: discord.Guild) -> str:
	server_folder = INFO_DIR / "Servers" / str(guild.id)
	dp_logs_folder = server_folder / "dp logs"
	logs_json = dp_logs_folder / "logs.json"
	logs_txt = dp_logs_folder / "logs.txt"
	settings_json = server_folder / "settings.json"
	server_user_json = server_folder / "user_data.json"

	required_paths = [
		server_folder,
		dp_logs_folder,
		logs_json,
		logs_txt,
		settings_json,
		server_user_json,
	]
	if any(not path.exists() for path in required_paths):
		return "invalid"

	settings = read_json_safe(settings_json)
	server_users = read_json_safe(server_user_json)
	if settings is None or server_users is None:
		return "invalid"

	needs_update = False
	if settings.get("guild_id") != guild.id:
		needs_update = True
	if settings.get("guild_name") != guild.name:
		needs_update = True
	if "mod_log_channel_id" not in settings:
		needs_update = True

	if server_users.get("guild_id") != guild.id:
		needs_update = True
	if server_users.get("guild_name") != guild.name:
		needs_update = True
	if not isinstance(server_users.get("users", {}), dict):
		needs_update = True

	return "updated" if needs_update else "valid"


def build_server_boot_results() -> None:
	SERVER_BOOT_RESULTS.clear()
	for guild in bot.guilds:
		initial_status = get_server_storage_status(guild)
		action = ""
		if initial_status == "invalid":
			action = "adding server to server folder"
		elif initial_status == "updated":
			action = "updating servers info"

		# Always ensure storage exists and metadata is fresh before final status line.
		ensure_server_storage(guild.id, guild.name)

		SERVER_BOOT_RESULTS.append(
			{
				"guild_name": guild.name,
				"guild_id": guild.id,
				"user_count": guild.member_count or 0,
				"initial_status": initial_status,
				"action": action,
				"final_status": "valid",
			}
		)


async def print_startup_report() -> None:
	servers = len(bot.guilds)
	users = sum((guild.member_count or 0) for guild in bot.guilds)
	roles = sum(len(guild.roles) for guild in bot.guilds)
	prefix_commands = len(bot.commands)
	slash_commands = len(bot.tree.get_commands())
	total_command_endpoints = prefix_commands + slash_commands

	separator = colorize(SEPARATOR_CHAR * SEPARATOR_WIDTH, ANSI_CYAN)
	default_art = [
		"  .-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-.",
		"  |   _____ _                          _____          _       |",
		"  |  / ____| |                        / ____|        | |      |",
		"  | | (___ | | ___  ___ _ __   ___  | |     __ _ ___| |_    |",
		"  |  \\___ \\| |/ _ \\/ _ \\ '_ \\/ _ \\ | |    / _` / __| __|   |",
		"  |  ____) | |  __/  __/ |_) | (__  | |___| (_| \\__ \\ |_    |",
		"  | |_____/|_|\\___|\\___| .__/ \\___|  \\_____\\__,_|___/\\__|   |",
		"  |                      | |                                  |",
		"  |                      |_|                                  |",
		"  '=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-='",
	]

	custom_art: list[str] = []
	for index in range(1, 16):
		line = os.getenv(f"STARTUP_ART_{index}")
		if line:
			custom_art.append(line)

	art = custom_art if custom_art else default_art

	await startup_print_line()
	for art_line in art:
		await startup_print_line(colorize(art_line, ANSI_CYAN))
	await startup_print_line(separator)
	await startup_print_line(colorize(f"{STARTUP_NAME} Boot Summary", ANSI_YELLOW))
	if not SERVER_BOOT_RESULTS:
		await startup_print_line("No servers connected.")
	else:
		for row in SERVER_BOOT_RESULTS:
			server_line = (
				f"{row['guild_name']}({row['guild_id']}) "
				f"user count({row['user_count']}) "
				f"info({row['initial_status']})"
			)
			if row["initial_status"] == "invalid":
				await startup_print_line(colorize(server_line, ANSI_RED))
			elif row["initial_status"] == "updated":
				await startup_print_line(colorize(server_line, ANSI_ORANGE))
			else:
				await startup_print_line(colorize(server_line, ANSI_GREEN))

			action = row["action"]
			if action:
				await startup_print_line(colorize(f"  {action}", ANSI_YELLOW))
				final_line = (
					f"{row['guild_name']}({row['guild_id']}) "
					f"user count({row['user_count']}) "
					f"info({row['final_status']})"
				)
				await startup_print_line(colorize(final_line, ANSI_GREEN))
	await startup_print_line(f"Servers: {servers}")
	await startup_print_line(f"Users:   {users}")
	await startup_print_line(f"Roles:   {roles}")
	await startup_print_line(
		f"Commands: {prefix_commands} prefix, {slash_commands} slash, {total_command_endpoints} total endpoints"
	)
	await startup_print_line(f"Slash Sync: {SYNCED_COMMANDS} slash command(s) -> {SYNC_SCOPE}")
	await startup_print_line(separator)
	await startup_print_line(colorize("Test Cog Sync Report (Cogs -> test/Cogs)", ANSI_YELLOW))
	if not TEST_SYNC_RESULTS:
		await startup_print_line(colorize("[DENIED] TEST COG SYNC: NOT AVAILABLE", ANSI_RED))
		await startup_print_line(colorize("  Reason: No source cogs found in Cogs/.", ANSI_ORANGE))
	else:
		for result in TEST_SYNC_RESULTS:
			status = result["status"]
			name = result["name"]
			details = result.get("details", "")
			tail = f" ({details})" if details else ""
			if status == "updating":
				await startup_print_line(colorize(f"[UPDATING] {name}{tail}", ANSI_ORANGE))
			else:
				await startup_print_line(colorize(f"[ACCEPTED] {name}{tail}", ANSI_GREEN))
	await startup_print_line(separator)
	await startup_print_line(colorize("Cog Load Report", ANSI_YELLOW))

	if not COG_RESULTS:
		await startup_print_line(colorize("[DENIED] COGS: NOT AVAILABLE", ANSI_RED))
		await startup_print_line(colorize("  Reason: No cog files found in Cogs/.", ANSI_ORANGE))
		await startup_print_line(colorize("  Fix: Add at least one .py cog file under Cogs/.", ANSI_ORANGE))
	else:
		for result in COG_RESULTS:
			status = result["status"]
			name = result["name"]
			if status == "accepted":
				await startup_print_line(colorize(f"[ACCEPTED] {name}", ANSI_GREEN))
			else:
				reason = result["reason"]
				hints = result["hints"]
				await startup_print_line(colorize(f"[DENIED] {name}", ANSI_RED))
				await startup_print_line(colorize(f"  Reason: {reason}", ANSI_RED))
				for hint in hints:
					await startup_print_line(colorize(f"  Fix: {hint}", ANSI_YELLOW))

	await startup_print_line(colorize("Test Cog Report (test/Cogs)", ANSI_YELLOW))
	if not TEST_COG_RESULTS:
		await startup_print_line(colorize("[DENIED] TEST COGS: NOT AVAILABLE", ANSI_RED))
		await startup_print_line(colorize("  Reason: No test cogs found in test/Cogs.", ANSI_ORANGE))
	else:
		for result in TEST_COG_RESULTS:
			status = result["status"]
			name = result["name"]
			if status == "accepted":
				extra = result.get("details", "")
				tail = f" ({extra})" if extra else ""
				await startup_print_line(colorize(f"[ACCEPTED] {name}{tail}", ANSI_GREEN))
			else:
				reason = result.get("reason", "Unknown error")
				await startup_print_line(colorize(f"[DENIED] {name}", ANSI_RED))
				await startup_print_line(colorize(f"  Reason: {reason}", ANSI_RED))
				for hint in result.get("hints", []):
					await startup_print_line(colorize(f"  Fix: {hint}", ANSI_YELLOW))

	await startup_print_line(separator)


@bot.tree.command(name="ping", description="Check if the bot is online.")
async def ping(interaction: discord.Interaction) -> None:
	await interaction.response.send_message("Pong! Slash commands are working.")


@bot.tree.command(name="sync", description="Sync slash commands to the current guild or globally.")
@app_commands.describe(scope="Choose whether to sync to the current guild or globally.")
@app_commands.choices(
	scope=[
		app_commands.Choice(name="guild", value="guild"),
		app_commands.Choice(name="global", value="global"),
	],
)
async def sync_commands(interaction: discord.Interaction, scope: str = "guild") -> None:
	if not await bot.is_owner(interaction.user):
		await interaction.response.send_message("Only the bot owner can run this command.", ephemeral=True)
		return

	scope = scope.lower()
	if scope not in {"guild", "global"}:
		await interaction.response.send_message("Use /sync guild or /sync global", ephemeral=True)
		return

	if scope == "guild":
		if GUILD_ID is None:
			await interaction.response.send_message(
				"GUILD_ID is not set in env, so guild sync is unavailable.",
				ephemeral=True,
			)
			return
		guild = discord.Object(id=GUILD_ID)
		bot.tree.copy_global_to(guild=guild)
		synced = await bot.tree.sync(guild=guild)
		await interaction.response.send_message(f"Synced {len(synced)} command(s) to guild {GUILD_ID}.")
		return

	synced = await bot.tree.sync()
	await interaction.response.send_message(f"Synced {len(synced)} global command(s).")


@bot.event
async def on_message(message: discord.Message) -> None:
	if message.author.bot:
		return

	if message.content.startswith(PREFIX):
		try:
			await message.author.send("Sorry, try using the slash commands.")
		except discord.Forbidden:
			pass


@bot.event
async def on_ready() -> None:
	global STARTUP_PRINTED
	if not STARTUP_PRINTED:
		build_server_boot_results()
		await print_startup_report()
		STARTUP_PRINTED = True
	print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.event
async def on_disconnect() -> None:
	print("Bot disconnected from gateway.")


@bot.event
async def on_resumed() -> None:
	print("Bot session resumed.")


@bot.event
async def setup_hook() -> None:
	global SYNCED_COMMANDS, SYNC_SCOPE
	cogs_path = ROOT_DIR / "Cogs"
	test_root = TEST_ROOT_DIR
	test_cogs_path = test_root / "Cogs"
	test_run_id = create_test_run()

	await startup_spinner("Loading Cogs")
	TEST_SYNC_RESULTS.clear()
	if cogs_path.exists():
		TEST_SYNC_RESULTS.extend(sync_test_cogs(cogs_path, test_cogs_path))
	write_test_sync_results(test_run_id, TEST_SYNC_RESULTS)

	for extension_target in discover_extensions(ROOT_DIR, cogs_path):
		extension = extension_target["module"]
		name = extension_target["name"]
		kind = extension_target["kind"]
		try:
			await bot.load_extension(extension)
			COG_RESULTS.append(
				{
					"name": f"{name} ({kind})",
					"status": "accepted",
				}
			)
		except commands.ExtensionError as err:
			reason, hints = explain_cog_error(err)
			COG_RESULTS.append(
				{
					"name": f"{name} ({kind})",
					"status": "denied",
					"reason": reason,
					"hints": hints,
				}
			)
		except Exception as err:  # Safety catch for unexpected errors.
			reason, hints = explain_cog_error(err)
			COG_RESULTS.append(
				{
					"name": f"{name} ({kind})",
					"status": "denied",
					"reason": reason,
					"hints": hints,
				}
			)

	TEST_COG_RESULTS.clear()
	for extension_target in discover_extensions(test_root, test_cogs_path):
		extension = extension_target["module"]
		name = extension_target["name"]
		kind = extension_target["kind"]
		result_name = f"{name} ({kind})"
		try:
			commands_list, listeners_list = await run_test_extension_smoke(test_root, extension)
			TEST_COG_RESULTS.append(
				{
					"name": result_name,
					"status": "accepted",
					"details": f"commands={len(commands_list)}, listeners={len(listeners_list)}",
				}
			)
			write_test_cog_result(
				test_run_id,
				result_name,
				"accepted",
				None,
				commands_list,
				listeners_list,
			)
		except commands.ExtensionError as err:
			reason, hints = explain_cog_error(err)
			TEST_COG_RESULTS.append(
				{
					"name": result_name,
					"status": "denied",
					"reason": reason,
					"hints": hints,
				}
			)
			write_test_cog_result(
				test_run_id,
				result_name,
				"denied",
				reason,
				[("load_failed", "Cog failed before commands could be tested.", 0.0, "failed", reason)],
				[("load_failed", "Cog failed before events could be tested.", "failed", reason)],
			)
		except Exception as err:
			reason, hints = explain_cog_error(err)
			TEST_COG_RESULTS.append(
				{
					"name": result_name,
					"status": "denied",
					"reason": reason,
					"hints": hints,
				}
			)
			write_test_cog_result(
				test_run_id,
				result_name,
				"denied",
				reason,
				[("load_failed", "Cog failed before commands could be tested.", 0.0, "failed", reason)],
				[("load_failed", "Cog failed before events could be tested.", "failed", reason)],
			)

	if not SYNC_ON_STARTUP:
		SYNC_SCOPE = "disabled"
		SYNCED_COMMANDS = 0
		print("Slash sync on startup is disabled (SYNC_ON_STARTUP=false).")
		return

	if SYNC_MODE == "guild":
		if GUILD_ID is None:
			SYNC_SCOPE = "disabled"
			SYNCED_COMMANDS = 0
			print("SYNC_MODE is 'guild' but GUILD_ID is missing. Skipping slash sync.")
			return
		guild = discord.Object(id=GUILD_ID)
		bot.tree.copy_global_to(guild=guild)
		synced = await bot.tree.sync(guild=guild)
		SYNC_SCOPE = f"guild {GUILD_ID}"
		SYNCED_COMMANDS = len(synced)
		print(f"Synced {len(synced)} slash command(s) to guild {GUILD_ID}.")
	elif SYNC_MODE == "global":
		synced = await bot.tree.sync()
		SYNC_SCOPE = "global"
		SYNCED_COMMANDS = len(synced)
		print(
			f"Synced {len(synced)} global slash command(s). "
			"Global sync can take a little while to appear."
		)
	else:
		SYNC_SCOPE = "disabled"
		SYNCED_COMMANDS = 0
		print("Slash sync on startup is disabled (SYNC_MODE=none).")


if __name__ == "__main__":
	bot.run(TOKEN)
