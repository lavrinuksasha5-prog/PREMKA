import asyncio
import json
import random
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

StatusType = Literal[
    "pending",
    "proxy_ok",
    "ready_for_payment",
    "waiting_3ds_push",
    "done",
    "error",
]

STATE_FILE = Path("premium_runner_state.json")

DEVICE_PROFILES = [
    # iOS
    {"platform": "ios", "device_model": "iPhone 16 Pro Max", "system_version": "iOS 18.2", "app_version": "11.4"},
    {"platform": "ios", "device_model": "iPhone 16 Pro", "system_version": "iOS 18.1.1", "app_version": "11.4"},
    {"platform": "ios", "device_model": "iPhone 15 Pro", "system_version": "iOS 17.6.1", "app_version": "11.3.1"},
    {"platform": "ios", "device_model": "iPhone 14 Pro", "system_version": "iOS 17.5.1", "app_version": "11.2.4"},
    {"platform": "ios", "device_model": "iPhone 13", "system_version": "iOS 17.4", "app_version": "11.1.2"},
    # Android
    {"platform": "android", "device_model": "Samsung Galaxy S24 Ultra", "system_version": "Android 14", "app_version": "11.4.0"},
    {"platform": "android", "device_model": "Samsung Galaxy S23 Ultra", "system_version": "Android 14", "app_version": "11.3.1"},
    {"platform": "android", "device_model": "Google Pixel 9 Pro", "system_version": "Android 15", "app_version": "11.4.0"},
    {"platform": "android", "device_model": "Google Pixel 8", "system_version": "Android 14", "app_version": "11.3.0"},
    {"platform": "android", "device_model": "Xiaomi 14 Ultra", "system_version": "Android 14", "app_version": "11.3.1"},
    {"platform": "android", "device_model": "OnePlus 12", "system_version": "Android 14", "app_version": "11.2.5"},
    # Desktop / ПК / Ноуты
    {"platform": "desktop", "device_model": "Desktop PC (Win64)", "system_version": "Windows 11", "app_version": "5.8.3 x64"},
    {"platform": "desktop", "device_model": "ROG Gaming Laptop", "system_version": "Windows 11", "app_version": "5.8.3 x64"},
    {"platform": "desktop", "device_model": "Workstation PC", "system_version": "Windows 10", "app_version": "5.7.2 x64"},
    {"platform": "desktop", "device_model": "MacBook Pro 16", "system_version": "macOS 15.1", "app_version": "5.8.3 arm64"},
    {"platform": "desktop", "device_model": "MacBook Air M3", "system_version": "macOS 14.7", "app_version": "5.7.2 arm64"},
    {"platform": "desktop", "device_model": "Linux Desktop", "system_version": "Ubuntu 24.04", "app_version": "5.8.3 x64"},
]


@dataclass
class AccountItem:
    acc_id: str
    tdata_path: str
    proxy: str
    card_alias: str
    device_profile: dict
    status: StatusType = "pending"
    last_error: str = ""


async def check_tcp_proxy(proxy_url: str, timeout: float = 5.0) -> tuple[bool, str]:
    """Базовая техническая проверка доступности хоста и порта прокси."""
    if not proxy_url:
        return False, "Не задан прокси"
    parsed = urlparse(proxy_url if "://" in proxy_url else f"socks5://{proxy_url}")
    host = parsed.hostname
    port = parsed.port
    if not host or not port:
        return False, f"Битый формат прокси: {proxy_url}"

    try:
        conn = asyncio.open_connection(host, port)
        reader, writer = await asyncio.wait_for(conn, timeout=timeout)
        writer.close()
        await writer.wait_closed()
        return True, "OK"
    except Exception as exc:
        return False, f"Прокси недоступен ({exc})"


def build_items(
    tdata_paths: list[str],
    proxies: list[str],
    card_aliases: list[str],
    accounts_per_card: int = 3,
    prefer_desktop: bool = True,
) -> list[AccountItem]:
    """
    Собирает очередь: 1 карта на каждые 3 аккаунта.
    Для tdata по умолчанию подбирает десктопные профили (ПК/ноуты), если prefer_desktop=True.
    """
    pool = (
        [p for p in DEVICE_PROFILES if p["platform"] == "desktop"]
        if prefer_desktop
        else list(DEVICE_PROFILES)
    )
    if not pool:
        pool = list(DEVICE_PROFILES)

    items: list[AccountItem] = []
    for idx, tdata_path in enumerate(tdata_paths):
        proxy = proxies[idx % len(proxies)] if proxies else ""
        card_idx = idx // max(1, accounts_per_card)
        card_alias = (
            card_aliases[card_idx]
            if card_idx < len(card_aliases)
            else f"card_{card_idx + 1:02d}"
        )
        profile = dict(pool[idx % len(pool)])
        items.append(
            AccountItem(
                acc_id=f"acc_{idx + 1:03d}",
                tdata_path=tdata_path,
                proxy=proxy,
                card_alias=card_alias,
                device_profile=profile,
            )
        )
    return items


def save_items(items: list[AccountItem], path: Path = STATE_FILE) -> None:
    path.write_text(
        json.dumps([asdict(x) for x in items], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_items(path: Path = STATE_FILE) -> list[AccountItem]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return [AccountItem(**row) for row in data]


async def run_pipeline(
    items: list[AccountItem],
    min_pause: float = 10.0,
    max_pause: float = 25.0,
) -> None:
    active_card = None

    for item in items:
        if item.status == "done":
            continue

        if item.card_alias != active_card:
            active_card = item.card_alias
            print(f"\n>>> КАРТА В РАБОТЕ: {active_card} (лимит: до 3 аккаунтов) <<<")

        ok, msg = await check_tcp_proxy(item.proxy)
        if not ok:
            item.status = "error"
            item.last_error = msg
            save_items(items)
            print(f"[{item.acc_id}] ОШИБКА ПРОКСИ: {msg} — пропускаем.")
            continue

        item.status = "proxy_ok"
        item.last_error = ""
        save_items(items)

        dp_info = item.device_profile
        print(
            f"[{item.acc_id}] Прокси OK | tdata={item.tdata_path} | "
            f"профиль={dp_info['device_model']} ({dp_info['system_version']}, {dp_info['app_version']})"
        )

        item.status = "waiting_3ds_push"
        save_items(items)

        user_cmd = input(
            f"[{item.acc_id}] Карта [{item.card_alias}]: введи данные, подтверди пуш в банке.\n"
            f"Нажми Enter (успешно) или введи 'err' (ошибка/откат): "
        ).strip().lower()

        if user_cmd == "err":
            item.status = "error"
            item.last_error = "Отмечено пользователем как ошибка оплаты/пуша"
            save_items(items)
            print(f"[{item.acc_id}] Зафиксирована ошибка.")
            continue

        item.status = "done"
        save_items(items)
        print(f"[{item.acc_id}] Готово.")

        pause = random.uniform(min_pause, max_pause)
        print(f"Пауза {pause:.1f} сек перед следующим аккаунтом...")
        await asyncio.sleep(pause)


if __name__ == "__main__":
    sample_tdata = [f"./tdata_pool/acc_{i}" for i in range(1, 7)]
    sample_proxies = [
        "socks5://user:pass@1.2.3.4:1080",
        "socks5://user:pass@5.6.7.8:1080",
    ]
    sample_cards = ["card_set_1", "card_set_2"]

    queue = load_items() or build_items(
        tdata_paths=sample_tdata,
        proxies=sample_proxies,
        card_aliases=sample_cards,
        accounts_per_card=3,
        prefer_desktop=True,
    )
    save_items(queue)
    asyncio.run(run_pipeline(queue))
