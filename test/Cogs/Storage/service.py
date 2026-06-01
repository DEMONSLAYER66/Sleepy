from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[2]
INFO_DIR = ROOT_DIR / "Info Folder"
SERVERS_DIR = INFO_DIR / "Servers"
LOGGING_DB_PATH = SERVERS_DIR / "Logging.db"
GLOBAL_USER_DB_PATH = INFO_DIR / "user_data.db"
GLOBAL_USER_STATE_PATH = INFO_DIR / "user_data.json"


def _server_folder(guild_id: int) -> Path:
    return SERVERS_DIR / str(guild_id)


def _dp_logs_folder(guild_id: int) -> Path:
    return _server_folder(guild_id) / "dp logs"


def _logs_json_path(guild_id: int) -> Path:
    return _dp_logs_folder(guild_id) / "logs.json"


def _logs_txt_path(guild_id: int) -> Path:
    return _dp_logs_folder(guild_id) / "logs.txt"


def _settings_json_path(guild_id: int) -> Path:
    return _server_folder(guild_id) / "settings.json"


def _server_user_data_json_path(guild_id: int) -> Path:
    return _server_folder(guild_id) / "user_data.json"


def _read_json_file(path: Path, default_value):
    if not path.exists():
        return default_value

    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default_value


def _write_json_file(path: Path, payload: object) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_global_user_storage() -> None:
    INFO_DIR.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(GLOBAL_USER_DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS global_users (
                user_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL,
                display_name TEXT NOT NULL,
                last_event TEXT,
                last_details TEXT,
                last_actor_id INTEGER,
                last_guild_id INTEGER,
                last_guild_name TEXT,
                updated_utc TEXT NOT NULL,
                event_count INTEGER NOT NULL DEFAULT 0,
                economy_balance INTEGER NOT NULL DEFAULT 0,
                economy_bank INTEGER NOT NULL DEFAULT 0,
                economy_xp INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS global_user_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_utc TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                display_name TEXT NOT NULL,
                event TEXT NOT NULL,
                details TEXT,
                actor_id INTEGER,
                guild_id INTEGER,
                guild_name TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_global_user_events_user_id
            ON global_user_events(user_id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_global_user_events_timestamp
            ON global_user_events(timestamp_utc)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS global_storage_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

        migrated = conn.execute(
            "SELECT value FROM global_storage_meta WHERE key = ?",
            ("migrated_from_json",),
        ).fetchone()

        if migrated is None:
            payload = _read_json_file(GLOBAL_USER_STATE_PATH, {"users": {}})
            users = payload.get("users", {}) if isinstance(payload, dict) else {}
            if isinstance(users, dict):
                for key, value in users.items():
                    if not isinstance(value, dict):
                        continue
                    try:
                        user_id = int(value.get("user_id", key))
                    except (TypeError, ValueError):
                        continue

                    conn.execute(
                        """
                        INSERT INTO global_users (
                            user_id,
                            username,
                            display_name,
                            last_event,
                            last_details,
                            last_actor_id,
                            last_guild_id,
                            last_guild_name,
                            updated_utc,
                            event_count
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET
                            username = excluded.username,
                            display_name = excluded.display_name,
                            last_event = excluded.last_event,
                            last_details = excluded.last_details,
                            last_actor_id = excluded.last_actor_id,
                            last_guild_id = excluded.last_guild_id,
                            last_guild_name = excluded.last_guild_name,
                            updated_utc = excluded.updated_utc,
                            event_count = excluded.event_count
                        """,
                        (
                            user_id,
                            str(value.get("username", "unknown")),
                            str(value.get("display_name", "unknown")),
                            value.get("last_event"),
                            value.get("last_details"),
                            value.get("last_actor_id"),
                            value.get("last_guild_id"),
                            value.get("last_guild_name"),
                            str(value.get("updated_utc", _utc_now_iso())),
                            int(value.get("event_count", 0)),
                        ),
                    )

            conn.execute(
                "INSERT INTO global_storage_meta (key, value) VALUES (?, ?)",
                ("migrated_from_json", _utc_now_iso()),
            )

        conn.commit()


def _ensure_logging_storage() -> None:
    INFO_DIR.mkdir(parents=True, exist_ok=True)
    SERVERS_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(LOGGING_DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS "server info" (
                guild_id INTEGER PRIMARY KEY,
                server_name TEXT NOT NULL,
                number_of_logs_logged INTEGER NOT NULL DEFAULT 0,
                latest_log TEXT
            )
            """
        )
        conn.commit()


def _ensure_server_info_row(guild_id: int, guild_name: str) -> None:
    _ensure_logging_storage()
    with sqlite3.connect(LOGGING_DB_PATH) as conn:
        conn.execute(
            '''
            INSERT INTO "server info" (guild_id, server_name, number_of_logs_logged, latest_log)
            VALUES (?, ?, 0, NULL)
            ON CONFLICT(guild_id) DO UPDATE SET
                server_name = excluded.server_name
            ''',
            (guild_id, guild_name),
        )
        conn.commit()


def _record_server_info_log(guild_id: int, guild_name: str, latest_log: str) -> None:
    _ensure_logging_storage()
    with sqlite3.connect(LOGGING_DB_PATH) as conn:
        conn.execute(
            '''
            INSERT INTO "server info" (guild_id, server_name, number_of_logs_logged, latest_log)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                server_name = excluded.server_name,
                number_of_logs_logged = "server info".number_of_logs_logged + 1,
                latest_log = excluded.latest_log
            ''',
            (guild_id, guild_name, latest_log),
        )
        conn.commit()


def ensure_server_storage(guild_id: int, guild_name: str) -> tuple[Path, Path, Path]:
    SERVERS_DIR.mkdir(parents=True, exist_ok=True)
    server_folder = _server_folder(guild_id)
    dp_logs_folder = _dp_logs_folder(guild_id)
    server_folder.mkdir(parents=True, exist_ok=True)
    dp_logs_folder.mkdir(parents=True, exist_ok=True)

    logs_json = _logs_json_path(guild_id)
    if not logs_json.exists():
        _write_json_file(
            logs_json,
            {
                "guild_id": guild_id,
                "guild_name": guild_name,
                "updated_utc": _utc_now_iso(),
                "entries": [],
            },
        )

    logs_txt = _logs_txt_path(guild_id)
    if not logs_txt.exists():
        logs_txt.write_text(
            f"DP logs for {guild_name} ({guild_id})\n",
            encoding="utf-8",
        )

    settings_json = _settings_json_path(guild_id)
    if not settings_json.exists():
        _write_json_file(
            settings_json,
            {
                "guild_id": guild_id,
                "guild_name": guild_name,
                "mod_log_channel_id": None,
                "updated_utc": _utc_now_iso(),
            },
        )
    else:
        settings = _read_json_file(settings_json, {})
        settings["guild_id"] = guild_id
        settings["guild_name"] = guild_name
        settings["updated_utc"] = _utc_now_iso()
        if "mod_log_channel_id" not in settings:
            settings["mod_log_channel_id"] = None
        _write_json_file(settings_json, settings)

    server_user_data = _server_user_data_json_path(guild_id)
    if not server_user_data.exists():
        _write_json_file(
            server_user_data,
            {
                "guild_id": guild_id,
                "guild_name": guild_name,
                "updated_utc": _utc_now_iso(),
                "users": {},
            },
        )
    else:
        payload = _read_json_file(server_user_data, {})
        payload["guild_id"] = guild_id
        payload["guild_name"] = guild_name
        payload["updated_utc"] = _utc_now_iso()
        payload.setdefault("users", {})
        _write_json_file(server_user_data, payload)

    _ensure_server_info_row(guild_id, guild_name)
    _ensure_global_user_storage()

    return logs_json, logs_txt, settings_json


def _update_server_user_moderation_data(
    guild_id: int,
    guild_name: str,
    event_type: str,
    reason: str | None,
    user_id: int | None,
    moderator_id: int | None,
    channel_id: int | None,
    message_id: int | None,
    target_id: int | None,
    username: str | None,
    display_name: str | None,
) -> None:
    tracked_id = target_id or user_id
    if tracked_id is None:
        return

    ensure_server_storage(guild_id, guild_name)
    path = _server_user_data_json_path(guild_id)
    payload = _read_json_file(
        path,
        {
            "guild_id": guild_id,
            "guild_name": guild_name,
            "updated_utc": _utc_now_iso(),
            "users": {},
        },
    )
    users = payload.setdefault("users", {})
    key = str(tracked_id)
    user_payload = users.get(key, {})

    user_payload["user_id"] = tracked_id
    if username:
        user_payload["username"] = username
    if display_name:
        user_payload["display_name"] = display_name
    user_payload["updated_utc"] = _utc_now_iso()
    user_payload["last_event"] = event_type
    user_payload["last_reason"] = reason
    user_payload["warn_count"] = int(user_payload.get("warn_count", 0))
    user_payload["ban_count"] = int(user_payload.get("ban_count", 0))
    user_payload["kick_count"] = int(user_payload.get("kick_count", 0))
    user_payload["timeout_applied_count"] = int(user_payload.get("timeout_applied_count", 0))
    user_payload["timeout_removed_count"] = int(user_payload.get("timeout_removed_count", 0))

    if event_type == "warn":
        user_payload["warn_count"] += 1
    elif event_type == "ban":
        user_payload["ban_count"] += 1
    elif event_type == "unban" and user_payload["ban_count"] > 0:
        user_payload["ban_count"] -= 1
    elif event_type == "kick":
        user_payload["kick_count"] += 1
    elif event_type == "timeout_applied":
        user_payload["timeout_applied_count"] += 1
    elif event_type == "timeout_removed":
        user_payload["timeout_removed_count"] += 1

    history = user_payload.get("history", [])
    if not isinstance(history, list):
        history = []
    history.append(
        {
            "timestamp_utc": _utc_now_iso(),
            "event_type": event_type,
            "reason": reason,
            "moderator_id": moderator_id,
            "channel_id": channel_id,
            "message_id": message_id,
        }
    )
    user_payload["history"] = history[-100:]

    users[key] = user_payload
    payload["updated_utc"] = _utc_now_iso()
    _write_json_file(path, payload)


def get_server_setting(guild_id: int, key: str) -> str | None:
    settings_json = _settings_json_path(guild_id)
    if not settings_json.exists():
        return None

    payload = _read_json_file(settings_json, {})
    value = payload.get(key)
    if value is None:
        return None
    return str(value)


def set_server_setting(guild_id: int, guild_name: str, key: str, value: str) -> None:
    ensure_server_storage(guild_id, guild_name)
    settings_json = _settings_json_path(guild_id)
    payload = _read_json_file(settings_json, {})
    payload["guild_id"] = guild_id
    payload["guild_name"] = guild_name
    payload[key] = value
    payload["updated_utc"] = _utc_now_iso()
    _write_json_file(settings_json, payload)


def clear_server_setting(guild_id: int, guild_name: str, key: str) -> None:
    ensure_server_storage(guild_id, guild_name)
    settings_json = _settings_json_path(guild_id)
    payload = _read_json_file(settings_json, {})
    payload["guild_id"] = guild_id
    payload["guild_name"] = guild_name
    payload[key] = None
    payload["updated_utc"] = _utc_now_iso()
    _write_json_file(settings_json, payload)


def add_server_log_event(
    guild_id: int,
    guild_name: str,
    event_type: str,
    reason: str | None = None,
    user_id: int | None = None,
    moderator_id: int | None = None,
    channel_id: int | None = None,
    message_id: int | None = None,
    target_id: int | None = None,
    metadata: dict[str, str | int | bool | None] | None = None,
    username: str | None = None,
    display_name: str | None = None,
) -> None:
    ensure_server_storage(guild_id, guild_name)

    logs_json = _logs_json_path(guild_id)
    payload = _read_json_file(
        logs_json,
        {
            "guild_id": guild_id,
            "guild_name": guild_name,
            "updated_utc": _utc_now_iso(),
            "entries": [],
        },
    )

    entry = {
        "timestamp_utc": _utc_now_iso(),
        "event_type": event_type,
        "reason": reason,
        "user_id": user_id,
        "moderator_id": moderator_id,
        "channel_id": channel_id,
        "message_id": message_id,
        "target_id": target_id,
        "metadata": metadata or {},
    }
    payload["guild_id"] = guild_id
    payload["guild_name"] = guild_name
    payload["updated_utc"] = entry["timestamp_utc"]
    payload.setdefault("entries", [])
    payload["entries"].append(entry)
    _write_json_file(logs_json, payload)

    _record_server_info_log(
        guild_id=guild_id,
        guild_name=guild_name,
        latest_log=f"{entry['timestamp_utc']} {event_type}",
    )

    txt_line = (
        f"[{entry['timestamp_utc']}] event={event_type} "
        f"user_id={user_id} moderator_id={moderator_id} "
        f"target_id={target_id} channel_id={channel_id} "
        f"message_id={message_id} reason={reason or ''}"
    )
    with _logs_txt_path(guild_id).open("a", encoding="utf-8") as f:
        f.write(txt_line + "\n")

    _update_server_user_moderation_data(
        guild_id=guild_id,
        guild_name=guild_name,
        event_type=event_type,
        reason=reason,
        user_id=user_id,
        moderator_id=moderator_id,
        channel_id=channel_id,
        message_id=message_id,
        target_id=target_id,
        username=username,
        display_name=display_name,
    )


def get_server_user_record(guild_id: int, user_id: int) -> dict | None:
    path = _server_user_data_json_path(guild_id)
    payload = _read_json_file(path, {})
    users = payload.get("users", {}) if isinstance(payload, dict) else {}
    if not isinstance(users, dict):
        return None
    record = users.get(str(user_id))
    if not isinstance(record, dict):
        return None
    return record


def get_server_summary(guild_id: int) -> dict[str, int]:
    payload = _read_json_file(_server_user_data_json_path(guild_id), {})
    users = payload.get("users", {}) if isinstance(payload, dict) else {}
    if not isinstance(users, dict):
        return {
            "tracked_users": 0,
            "total_warns": 0,
            "total_bans": 0,
            "total_kicks": 0,
        }

    total_warns = 0
    total_bans = 0
    total_kicks = 0
    for value in users.values():
        if not isinstance(value, dict):
            continue
        total_warns += int(value.get("warn_count", 0))
        total_bans += int(value.get("ban_count", 0))
        total_kicks += int(value.get("kick_count", 0))

    return {
        "tracked_users": len(users),
        "total_warns": total_warns,
        "total_bans": total_bans,
        "total_kicks": total_kicks,
    }


def get_global_user_record(user_id: int) -> dict | None:
    _ensure_global_user_storage()
    with sqlite3.connect(GLOBAL_USER_DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT
                user_id,
                username,
                display_name,
                last_event,
                last_details,
                last_actor_id,
                last_guild_id,
                last_guild_name,
                updated_utc,
                event_count,
                economy_balance,
                economy_bank,
                economy_xp
            FROM global_users
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

    if row is None:
        return None

    return {
        "user_id": row[0],
        "username": row[1],
        "display_name": row[2],
        "last_event": row[3],
        "last_details": row[4],
        "last_actor_id": row[5],
        "last_guild_id": row[6],
        "last_guild_name": row[7],
        "updated_utc": row[8],
        "event_count": row[9],
        "economy_balance": row[10],
        "economy_bank": row[11],
        "economy_xp": row[12],
    }


def append_global_user_event(
    user_id: int,
    username: str,
    display_name: str,
    event: str,
    details: str = "",
    actor_id: int | None = None,
    guild_id: int | None = None,
    guild_name: str | None = None,
) -> None:
    _ensure_global_user_storage()

    now_utc = _utc_now_iso()
    with sqlite3.connect(GLOBAL_USER_DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO global_user_events (
                timestamp_utc,
                user_id,
                username,
                display_name,
                event,
                details,
                actor_id,
                guild_id,
                guild_name
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_utc,
                user_id,
                username,
                display_name,
                event,
                details,
                actor_id,
                guild_id,
                guild_name,
            ),
        )
        conn.execute(
            """
            INSERT INTO global_users (
                user_id,
                username,
                display_name,
                last_event,
                last_details,
                last_actor_id,
                last_guild_id,
                last_guild_name,
                updated_utc,
                event_count
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                display_name = excluded.display_name,
                last_event = excluded.last_event,
                last_details = excluded.last_details,
                last_actor_id = excluded.last_actor_id,
                last_guild_id = excluded.last_guild_id,
                last_guild_name = excluded.last_guild_name,
                updated_utc = excluded.updated_utc,
                event_count = global_users.event_count + 1
            """,
            (
                user_id,
                username,
                display_name,
                event,
                details,
                actor_id,
                guild_id,
                guild_name,
                now_utc,
            ),
        )
        conn.commit()
