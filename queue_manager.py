import asyncio
import json
import random
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Literal

StatusType = Literal["pending", "in_progress", "waiting_3ds", "done", "error"]
STATE_FILE = Path("premium_queue_state.json")


@dataclass
class AccountTask:
    acc_id: str
    tdata_path: str
    proxy: str
    device_profile: dict
    card_alias: str
    status: StatusType = "pending"
    note: str = ""


def make_device_profile(index: int) -> dict:
    """Генерирует изолированный профиль параметров устройства под конкретную сессию."""
    models = [
        ("iPhone 15 Pro", "iOS 18.1", "11.3.1"),
        ("iPhone 14 Pro", "iOS 17.6", "11.2.4"),
        ("Samsung Galaxy S24", "Android 14", "11.3.0"),
        ("Pixel 8 Pro", "Android 15", "11.3.1"),
    ]
    model, os_ver, app_ver = models[index % len(models)]
    return {
        "device_model": model,
        "system_version": os_ver,
        "app_version": app_ver,
        "lang_code": "ru",
    }


def build_queue(
    tdata_list: list[str],
    proxies: list[str],
    card_aliases: list[str],
    accounts_per_card: int = 3,
) -> list[AccountTask]:
    """Формирует очередь: по умолчанию 1 карта на каждые 3 аккаунта."""
    tasks: list[AccountTask] = []
    for idx, tdata_path in enumerate(tdata_list):
        proxy = proxies[idx % len(proxies)] if proxies else ""
        card_idx = idx // max(1, accounts_per_card)
        card_alias = (
            card_aliases[card_idx]
            if card_idx < len(card_aliases)
            else f"card_{card_idx + 1:02d}"
        )
        tasks.append(
            AccountTask(
                acc_id=f"acc_{idx + 1:03d}",
                tdata_path=tdata_path,
                proxy=proxy,
                device_profile=make_device_profile(idx),
                card_alias=card_alias,
            )
        )
    return tasks


def save_state(tasks: list[AccountTask], path: Path = STATE_FILE) -> None:
    payload = [asdict(t) for t in tasks]
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_state(path: Path = STATE_FILE) -> list[AccountTask]:
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [AccountTask(**item) for item in raw]


async def run_step_by_step(tasks: list[AccountTask], min_delay: float = 8.0, max_delay: float = 20.0):
    """Поочерёдно ведёт аккаунты с паузой на ввод карты и подтверждение пуша."""
    current_card = None

    for task in tasks:
        if task.status == "done":
            continue

        if task.card_alias != current_card:
            current_card = task.card_alias
            print(f"\n=== Переключаемся на карту: {current_card} ===")

        task.status = "in_progress"
        save_state(tasks)
        print(
            f"[{task.acc_id}] Старт | tdata={task.tdata_path} | proxy={task.proxy} | "
            f"device={task.device_profile['device_model']} | карта={task.card_alias}"
        )

        # Здесь подключается логика открытия сессии с прокси и профилем устройства
        task.status = "waiting_3ds"
        save_state(tasks)
        input(
            f"[{task.acc_id}] Введи данные карты ({task.card_alias}) и подтверди пуш в банке, "
            f"затем нажми Enter для продолжения..."
        )

        task.status = "done"
        task.note = "Оплата подтверждена"
        save_state(tasks)
        print(f"[{task.acc_id}] Готово.")

        delay = random.uniform(min_delay, max_delay)
        print(f"Пауза {delay:.1f} сек перед следующим аккаунтом...")
        await asyncio.sleep(delay)


if __name__ == "__main__":
    sample_tdata = [f"./sessions/tdata_{i}" for i in range(1, 7)]
    sample_proxies = ["socks5://user:pass@ip1:port", "socks5://user:pass@ip2:port"]
    sample_cards = ["main_card_1", "main_card_2"]

    queue = load_state() or build_queue(sample_tdata, sample_proxies, sample_cards, accounts_per_card=3)
    save_state(queue)
    asyncio.run(run_step_by_step(queue))
