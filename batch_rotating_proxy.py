import asyncio
import json
import random
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

StatusType = Literal["pending", "proxy_ok", "waiting_3ds_push", "done", "error"]
BATCH_STATE_FILE = Path("current_batch_state.json")

DEVICE_PROFILES = [
    {"platform": "desktop", "device_model": "Desktop PC (Win64)", "system_version": "Windows 11", "app_version": "5.8.3 x64"},
    {"platform": "desktop", "device_model": "ROG Gaming Laptop", "system_version": "Windows 11", "app_version": "5.8.3 x64"},
    {"platform": "desktop", "device_model": "Workstation PC", "system_version": "Windows 10", "app_version": "5.7.2 x64"},
    {"platform": "desktop", "device_model": "MacBook Pro 16", "system_version": "macOS 15.1", "app_version": "5.8.3 arm64"},
    {"platform": "ios", "device_model": "iPhone 16 Pro", "system_version": "iOS 18.1.1", "app_version": "11.4"},
    {"platform": "android", "device_model": "Samsung Galaxy S24 Ultra", "system_version": "Android 14", "app_version": "11.4.0"},
]


@dataclass
class ParsedProxy:
    raw: str
    scheme: str
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    def to_url(self) -> str:
        auth = ""
        if self.username is not None and self.password is not None:
            auth = f"{self.username}:{self.password}@"
        elif self.username is not None:
            auth = f"{self.username}@"
        return f"{self.scheme}://{auth}{self.host}:{self.port}"


@dataclass
class BatchAccountTask:
    acc_id: str
    session_path: str
    json_path: str | None
    proxy_raw: str
    proxy_url: str
    card_alias: str
    device_profile: dict
    status: StatusType = "pending"
    last_error: str = ""


def parse_proxy_string(proxy_str: str, default_scheme: str = "socks5") -> ParsedProxy:
    """
    Поддерживает форматы:
    - scheme://user:pass@host:port / scheme://host:port
    - user:pass@host:port
    - host:port:user:pass
    - host:port
    """
    s = proxy_str.strip()
    if not s:
        raise ValueError("Пустая строка прокси")

    if "://" in s:
        parsed = urlparse(s)
        if not parsed.hostname or not parsed.port:
            raise ValueError(f"Некорректный URL прокси: {proxy_str}")
        return ParsedProxy(
            raw=s,
            scheme=(parsed.scheme or default_scheme).lower(),
            host=parsed.hostname,
            port=int(parsed.port),
            username=parsed.username,
            password=parsed.password,
        )

    if "@" in s:
        creds_part, addr_part = s.rsplit("@", 1)
        if ":" not in addr_part:
            raise ValueError(f"Нет порта в адресе прокси: {proxy_str}")
        host, port_str = addr_part.rsplit(":", 1)
        user, pwd = (creds_part.split(":", 1) + [None])[:2] if ":" in creds_part else (creds_part, None)
        return ParsedProxy(
            raw=s,
            scheme=default_scheme,
            host=host.strip(),
            port=int(port_str.strip()),
            username=user,
            password=pwd,
        )

    parts = s.split(":")
    if len(parts) == 2:
        host, port_str = parts
        return ParsedProxy(raw=s, scheme=default_scheme, host=host.strip(), port=int(port_str.strip()))
    if len(parts) >= 4:
        host, port_str, user = parts[0], parts[1], parts[2]
        pwd = ":".join(parts[3:])
        return ParsedProxy(
            raw=s,
            scheme=default_scheme,
            host=host.strip(),
            port=int(port_str.strip()),
            username=user,
            password=pwd,
        )

    raise ValueError(f"Неподдерживаемый формат прокси: {proxy_str}")


async def check_proxy_tcp(parsed: ParsedProxy, timeout: float = 5.0) -> tuple[bool, str]:
    try:
        conn = asyncio.open_connection(parsed.host, parsed.port)
        reader, writer = await asyncio.wait_for(conn, timeout=timeout)
        writer.close()
        await writer.wait_closed()
        return True, "TCP OK"
    except Exception as exc:
        return False, f"Ошибка подключения к {parsed.host}:{parsed.port} ({exc})"


def load_device_profile_from_json(json_file: Path | None, fallback_idx: int) -> dict:
    base = dict(DEVICE_PROFILES[fallback_idx % len(DEVICE_PROFILES)])
    if not json_file or not json_file.exists():
        return base
    try:
        data = json.loads(json_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in ("device_model", "system_version", "app_version", "lang_code", "system_lang_code"):
                if data.get(key):
                    base[key] = data[key]
    except Exception:
        pass
    return base


def build_batch_tasks(
    rotating_proxy_str: str,
    account_pairs: list[tuple[str, str | None]],
    card_aliases: list[str],
    accounts_per_card: int = 3,
) -> list[BatchAccountTask]:
    """
    Берёт ОДНУ строку ротационного прокси и распределяет её на все аккаунты текущей пачки.
    На каждую новую пачку вызывается заново со свежим прокси и новыми аккаунтами.
    """
    parsed_proxy = parse_proxy_string(rotating_proxy_str)
    proxy_url = parsed_proxy.to_url()

    tasks: list[BatchAccountTask] = []
    for idx, (session_path, json_path) in enumerate(account_pairs):
        card_idx = idx // max(1, accounts_per_card)
        card_alias = (
            card_aliases[card_idx]
            if card_idx < len(card_aliases)
            else f"card_{card_idx + 1:02d}"
        )
        profile = load_device_profile_from_json(Path(json_path) if json_path else None, idx)
        tasks.append(
            BatchAccountTask(
                acc_id=f"acc_{idx + 1:03d}",
                session_path=session_path,
                json_path=json_path,
                proxy_raw=rotating_proxy_str.strip(),
                proxy_url=proxy_url,
                card_alias=card_alias,
                device_profile=profile,
            )
        )
    return tasks


def save_batch_state(tasks: list[BatchAccountTask], path: Path = BATCH_STATE_FILE) -> None:
    path.write_text(
        json.dumps([asdict(t) for t in tasks], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


async def run_batch(
    tasks: list[BatchAccountTask],
    min_pause: float = 8.0,
    max_pause: float = 20.0,
) -> None:
    active_card = None

    for task in tasks:
        if task.status == "done":
            continue

        if task.card_alias != active_card:
            active_card = task.card_alias
            print(f"\n=== Карта для следующих акков: {active_card} ===")

        parsed = parse_proxy_string(task.proxy_raw)
        ok, info = await check_proxy_tcp(parsed)
        if not ok:
            task.status = "error"
            task.last_error = info
            save_batch_state(tasks)
            print(f"[{task.acc_id}] {info} — пропуск.")
            continue

        task.status = "proxy_ok"
        task.last_error = ""
        save_batch_state(tasks)
        print(
            f"[{task.acc_id}] {info} | session={task.session_path} | "
            f"proxy={task.proxy_url} | device={task.device_profile['device_model']}"
        )

        task.status = "waiting_3ds_push"
        save_batch_state(tasks)
        ans = input(
            f"[{task.acc_id}] Карта [{task.card_alias}]: введи реквизиты и подтверди пуш. "
            f"Enter = готово, 'err' = ошибка: "
        ).strip().lower()

        if ans == "err":
            task.status = "error"
            task.last_error = "Ошибка оплаты/пуша"
            save_batch_state(tasks)
            continue

        task.status = "done"
        save_batch_state(tasks)
        print(f"[{task.acc_id}] Отмечено как готовое.")

        pause = random.uniform(min_pause, max_pause)
        print(f"Пауза {pause:.1f} сек...")
        await asyncio.sleep(pause)

    print("\nПачка завершена. Закидывай новый ротационный прокси и следующую пачку аккаунтов.")


if __name__ == "__main__":
    rotating_proxy_input = "socks5://rot_user:rot_pass@gate.proxy.example:7000"

    current_batch_accounts = [
        ("./batch_1/79001110001.session", "./batch_1/79001110001.json"),
        ("./batch_1/79001110002.session", "./batch_1/79001110002.json"),
        ("./batch_1/79001110003.session", "./batch_1/79001110003.json"),
        ("./batch_1/79001110004.session", "./batch_1/79001110004.json"),
        ("./batch_1/79001110005.session", "./batch_1/79001110005.json"),
        ("./batch_1/79001110006.session", "./batch_1/79001110006.json"),
    ]
    cards_for_batch = ["card_1", "card_2"]

    batch_tasks = build_batch_tasks(
        rotating_proxy_str=rotating_proxy_input,
        account_pairs=current_batch_accounts,
        card_aliases=cards_for_batch,
        accounts_per_card=3,
    )
    save_batch_state(batch_tasks)
    asyncio.run(run_batch(batch_tasks))
