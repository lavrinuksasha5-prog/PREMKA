import asyncio
import json
import random
import zipfile
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

StatusType = Literal["pending", "proxy_ok", "waiting_3ds_push", "done", "error"]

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
class ArchiveSessionTask:
    acc_id: str
    archive_name: str
    session_path: str
    json_path: str | None
    proxy_raw: str
    proxy_url: str
    card_alias: str
    device_profile: dict
    status: StatusType = "pending"
    last_error: str = ""


def parse_proxy_string(proxy_str: str, default_scheme: str = "socks5") -> ParsedProxy:
    s = proxy_str.strip()
    if not s:
        raise ValueError("Пустая строка прокси для архива")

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


def unpack_and_collect_sessions(archive_path: Path, extract_root: Path = Path("./unpacked_archives")) -> list[tuple[str, str | None]]:
    """Распаковывает zip-архив в отдельную папку и собирает пары (.session, .json)."""
    target_dir = extract_root / archive_path.stem
    target_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(archive_path, "r") as zf:
        zf.extractall(target_dir)

    session_files = sorted(target_dir.rglob("*.session"))
    pairs: list[tuple[str, str | None]] = []
    for sess in session_files:
        candidate_json = sess.with_suffix(".json")
        json_str = str(candidate_json) if candidate_json.exists() else None
        pairs.append((str(sess), json_str))
    return pairs


def load_device_profile(json_file: Path | None, idx: int) -> dict:
    profile = dict(DEVICE_PROFILES[idx % len(DEVICE_PROFILES)])
    if json_file and json_file.exists():
        try:
            data = json.loads(json_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in ("device_model", "system_version", "app_version", "lang_code", "system_lang_code"):
                    if data.get(key):
                        profile[key] = data[key]
        except Exception:
            pass
    return profile


async def check_proxy_tcp(parsed: ParsedProxy, timeout: float = 5.0) -> tuple[bool, str]:
    try:
        conn = asyncio.open_connection(parsed.host, parsed.port)
        reader, writer = await asyncio.wait_for(conn, timeout=timeout)
        writer.close()
        await writer.wait_closed()
        return True, "TCP OK"
    except Exception as exc:
        return False, f"Ошибка подключения к {parsed.host}:{parsed.port} ({exc})"


def build_tasks_for_archive(
    archive_name: str,
    proxy_for_archive: str,
    session_pairs: list[tuple[str, str | None]],
    card_aliases: list[str],
    accounts_per_card: int = 3,
) -> list[ArchiveSessionTask]:
    parsed_proxy = parse_proxy_string(proxy_for_archive)
    proxy_url = parsed_proxy.to_url()

    tasks: list[ArchiveSessionTask] = []
    for idx, (sess_path, json_path) in enumerate(session_pairs):
        card_idx = idx // max(1, accounts_per_card)
        card_alias = (
            card_aliases[card_idx]
            if card_idx < len(card_aliases)
            else f"card_{card_idx + 1:02d}"
        )
        profile = load_device_profile(Path(json_path) if json_path else None, idx)
        tasks.append(
            ArchiveSessionTask(
                acc_id=f"{archive_name}_acc_{idx + 1:03d}",
                archive_name=archive_name,
                session_path=sess_path,
                json_path=json_path,
                proxy_raw=proxy_for_archive.strip(),
                proxy_url=proxy_url,
                card_alias=card_alias,
                device_profile=profile,
            )
        )
    return tasks


def state_file_for_archive(archive_name: str) -> Path:
    return Path(f"state_{archive_name}.json")


def save_archive_state(tasks: list[ArchiveSessionTask], archive_name: str) -> None:
    state_file_for_archive(archive_name).write_text(
        json.dumps([asdict(t) for t in tasks], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


async def run_archive_queue(
    tasks: list[ArchiveSessionTask],
    archive_name: str,
    min_pause: float = 8.0,
    max_pause: float = 20.0,
) -> None:
    if not tasks:
        print(f"[{archive_name}] В архиве не найдено .session файлов.")
        return

    parsed_proxy = parse_proxy_string(tasks[0].proxy_raw)
    ok, info = await check_proxy_tcp(parsed_proxy)
    print(f"[{archive_name}] Прокси архива ({parsed_proxy.host}:{parsed_proxy.port}): {info}")
    if not ok:
        for t in tasks:
            if t.status != "done":
                t.status = "error"
                t.last_error = info
        save_archive_state(tasks, archive_name)
        return

    active_card = None
    for task in tasks:
        if task.status == "done":
            continue

        if task.card_alias != active_card:
            active_card = task.card_alias
            print(f"\n=== [{archive_name}] Карта в работе: {active_card} ===")

        task.status = "proxy_ok"
        task.last_error = ""
        save_archive_state(tasks, archive_name)

        print(
            f"[{task.acc_id}] session={task.session_path} | proxy={task.proxy_url} | "
            f"device={task.device_profile['device_model']}"
        )

        task.status = "waiting_3ds_push"
        save_archive_state(tasks, archive_name)

        cmd = input(
            f"[{task.acc_id}] Карта [{task.card_alias}]: введи данные и подтверди пуш. "
            f"Enter = готово, 'err' = ошибка: "
        ).strip().lower()

        if cmd == "err":
            task.status = "error"
            task.last_error = "Отмечено как ошибка оплаты/пуша"
            save_archive_state(tasks, archive_name)
            continue

        task.status = "done"
        save_archive_state(tasks, archive_name)
        print(f"[{task.acc_id}] Готово.")

        pause = random.uniform(min_pause, max_pause)
        print(f"Пауза {pause:.1f} сек...")
        await asyncio.sleep(pause)

    print(f"\n[{archive_name}] Архив отработан. Загружай следующий архив со своим прокси.")


async def process_archive_with_proxy(
    archive_path_str: str,
    proxy_for_this_archive: str,
    card_aliases: list[str],
    accounts_per_card: int = 3,
) -> None:
    archive_path = Path(archive_path_str)
    archive_name = archive_path.stem
    pairs = unpack_and_collect_sessions(archive_path)
    tasks = build_tasks_for_archive(
        archive_name=archive_name,
        proxy_for_archive=proxy_for_this_archive,
        session_pairs=pairs,
        card_aliases=card_aliases,
        accounts_per_card=accounts_per_card,
    )
    save_archive_state(tasks, archive_name)
    await run_archive_queue(tasks, archive_name)


if __name__ == "__main__":
    # Пример запуска: под каждый архив передаётся свой прокси
    asyncio.run(
        process_archive_with_proxy(
            archive_path_str="./archives/pack_01.zip",
            proxy_for_this_archive="socks5://user:pass@proxy-pack-1:1080",
            card_aliases=["card_1", "card_2"],
            accounts_per_card=3,
        )
    )
