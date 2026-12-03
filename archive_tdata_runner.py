import json
import zipfile
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Literal

from archive_proxy_runner import ParsedProxy, parse_proxy_string
from strict_isolated_fingerprints import (
    IsolatedFingerprint,
    fingerprint_to_dict if False else asdict,
    generate_batch_isolated_fingerprints,
)

TdataStatus = Literal[
    "pending",
    "ready_to_buy",
    "waiting_card_or_push",
    "done",
    "error",
    "skipped",
]


@dataclass
class TdataAccountItem:
    acc_id: str
    archive_name: str
    tdata_dir: str
    label: str
    proxy_raw: str
    proxy_url: str
    card_alias: str
    fingerprint: dict
    status: TdataStatus = "pending"
    last_error: str = ""


def _looks_like_tdata_dir(folder: Path) -> bool:
    if not folder.is_dir():
        return False
    markers = {"key_datas", "D877F783D5D3EF8C"}
    entries = {p.name for p in folder.iterdir()}
    if entries & markers:
        return True
    return any(name.startswith("map") for name in entries)


def unpack_and_collect_tdata(
    archive_path: Path,
    extract_root: Path = Path("./unpacked_tdata"),
) -> list[tuple[str, str]]:
    """Распаковывает .zip с tdata в отдельную папку и собирает (путь_к_tdata, метка)."""
    target_dir = extract_root / archive_path.stem
    target_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(archive_path, "r") as zf:
        zf.extractall(target_dir)

    found_dirs: list[Path] = []
    if _looks_like_tdata_dir(target_dir):
        found_dirs.append(target_dir)

    for sub in sorted(target_dir.rglob("*")):
        if sub.name.lower() == "tdata" and sub.is_dir():
            found_dirs.append(sub)
        elif _looks_like_tdata_dir(sub):
            found_dirs.append(sub)

    unique_dirs: list[Path] = []
    seen: set[Path] = set()
    for d in found_dirs:
        resolved = d.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique_dirs.append(d)

    if not unique_dirs:
        top_items = [p for p in sorted(target_dir.iterdir()) if p.is_dir()]
        for item in top_items:
            unique_dirs.append(item)

    result: list[tuple[str, str]] = []
    for idx, d in enumerate(unique_dirs, start=1):
        parent_name = d.parent.name if d.name.lower() == "tdata" else d.name
        label = f"{parent_name} (#{idx})" if parent_name else f"tdata_{idx}"
        result.append((str(d), label))

    return result


def build_tdata_tasks(
    archive_name: str,
    proxy_for_archive: str,
    tdata_entries: list[tuple[str, str]],
    card_aliases: list[str],
    accounts_per_card: int = 3,
) -> list[TdataAccountItem]:
    parsed: ParsedProxy = parse_proxy_string(proxy_for_archive)
    proxy_url = parsed.to_url()

    isolated_fps: list[IsolatedFingerprint] = generate_batch_isolated_fingerprints(
        count=len(tdata_entries),
        archive_tag=archive_name,
    )

    tasks: list[TdataAccountItem] = []
    for idx, (tdata_dir, label) in enumerate(tdata_entries):
        card_idx = idx // max(1, accounts_per_card)
        card_alias = (
            card_aliases[card_idx]
            if card_idx < len(card_aliases)
            else f"card_{card_idx + 1:02d}"
        )
        fp_dict = asdict(isolated_fps[idx])
        tasks.append(
            TdataAccountItem(
                acc_id=f"{archive_name}_tdata_{idx + 1:03d}",
                archive_name=archive_name,
                tdata_dir=tdata_dir,
                label=label,
                proxy_raw=proxy_for_archive.strip(),
                proxy_url=proxy_url,
                card_alias=card_alias,
                fingerprint=fp_dict,
            )
        )
    return tasks


def tdata_state_path(archive_name: str) -> Path:
    return Path(f"tdata_state_{archive_name}.json")


def save_tdata_state(tasks: list[TdataAccountItem], archive_name: str) -> None:
    tdata_state_path(archive_name).write_text(
        json.dumps([asdict(t) for t in tasks], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
