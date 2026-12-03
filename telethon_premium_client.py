import asyncio
import json
from pathlib import Path
from typing import Any

from telethon import TelegramClient
from telethon.network import connection

from archive_proxy_runner import ParsedProxy


def _proxy_to_telethon(parsed: ParsedProxy) -> tuple | None:
    """Конвертирует ParsedProxy в формат прокси для Telethon."""
    proxy_type_map = {
        "socks5": "socks5",
        "socks5h": "socks5",
        "socks4": "socks4",
        "http": "http",
        "https": "http",
    }
    p_type = proxy_type_map.get(parsed.scheme.lower())
    if not p_type:
        return None
    return (p_type, parsed.host, parsed.port, True, parsed.username, parsed.password)


def _load_client_params(json_path: str | None) -> dict[str, Any]:
    """Достаёт параметры устройства/приложения из .json сессии, если они там есть."""
    defaults = {
        "device_model": "Desktop PC (Win64)",
        "system_version": "Windows 11",
        "app_version": "5.8.3 x64",
        "lang_code": "ru",
        "system_lang_code": "ru-RU",
    }
    if not json_path:
        return defaults

    p = Path(json_path)
    if not p.exists():
        return defaults

    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return defaults

        mapping = {
            "device_model": ["device_model", "device"],
            "system_version": ["system_version", "sdk", "os_version"],
            "app_version": ["app_version", "app"],
            "lang_code": ["lang_code", "lang"],
            "system_lang_code": ["system_lang_code", "system_lang"],
        }
        result = dict(defaults)
        for target_key, candidates in mapping.items():
            for k in candidates:
                if data.get(k):
                    result[target_key] = str(data[k])
                    break
        return result
    except Exception:
        return defaults


async def check_session_and_ping_premium_bot(
    session_path: str,
    json_path: str | None,
    parsed_proxy: ParsedProxy,
    api_id: int,
    api_hash: str,
    ping_bot: bool = True,
) -> dict[str, Any]:
    """
    Подключается к .session через прокси, проверяет статус аккаунта и наличие Premium,
    опционально пишет /start в @PremiumBot.
    """
    sess_file = Path(session_path)
    if not sess_file.exists():
        return {"ok": False, "error": f"Файл сессии не найден: {session_path}", "is_premium": False}

    # Telethon ожидает путь без расширения .session
    client_session_name = str(sess_file.with_suffix(""))
    params = _load_client_params(json_path)
    tl_proxy = _proxy_to_telethon(parsed_proxy)

    client = TelegramClient(
        client_session_name,
        api_id=api_id,
        api_hash=api_hash,
        proxy=tl_proxy,
        connection=connection.ConnectionTcpFull,
        device_model=params["device_model"],
        system_version=params["system_version"],
        app_version=params["app_version"],
        lang_code=params["lang_code"],
        system_lang_code=params["system_lang_code"],
        timeout=15,
        request_retries=1,
        connection_retries=1,
    )

    try:
        await asyncio.wait_for(client.connect(), timeout=20)
        if not await client.is_user_authorized():
            return {"ok": False, "error": "Сессия не авторизована (вылетела/требует вход)", "is_premium": False}

        me = await client.get_me()
        is_premium = bool(getattr(me, "premium", False))

        if ping_bot and not is_premium:
            try:
                await asyncio.wait_for(client.send_message("@PremiumBot", "/start"), timeout=10)
            except Exception as bot_exc:
                # Не валим весь шаг, если бот не ответил мгновенно — сам аккаунт при этом жив
                return {
                    "ok": True,
                    "error": "",
                    "is_premium": is_premium,
                    "username": getattr(me, "username", None),
                    "user_id": getattr(me, "id", None),
                    "bot_note": f"@PremiumBot: {bot_exc}",
                }

        return {
            "ok": True,
            "error": "",
            "is_premium": is_premium,
            "username": getattr(me, "username", None),
            "user_id": getattr(me, "id", None),
            "bot_note": "OK",
        }
    except asyncio.TimeoutError:
        return {"ok": False, "error": "Таймаут подключения через прокси/сессию", "is_premium": False}
    except Exception as exc:
        return {"ok": False, "error": f"Ошибка сессии: {exc}", "is_premium": False}
    finally:
        try:
            if client.is_connected():
                await client.disconnect()
        except Exception:
            pass
