import os
from typing import Any
import httpx


def _get_worker_config() -> tuple[str, str]:
    url = os.getenv("WORKER_URL", "").strip().rstrip("/")
    token = os.getenv("WORKER_TOKEN", "").strip()
    if not url or not token:
        raise RuntimeError("Не заданы WORKER_URL или WORKER_TOKEN в переменных Railway")
    return url, token


async def ping_worker() -> dict:
    url, token = _get_worker_config()
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            f"{url}/health",
            headers={"X-Worker-Token": token},
        )
        resp.raise_for_status()
        return resp.json()


async def send_archive_to_vps(
    zip_bytes: bytes,
    filename: str,
    chat_id: int,
    proxy: str,
    ping_bot: bool = True,
    two_fa: str | None = None,
    card_info: str | None = None,
) -> dict:
    url, token = _get_worker_config()
    data: dict[str, str] = {
        "chat_id": str(chat_id),
        "proxy": proxy,
        "ping_bot": "true" if ping_bot else "false",
    }
    if two_fa:
        data["two_fa"] = two_fa
    if card_info:
        data["card_info"] = card_info

    files = {"archive": (filename, zip_bytes, "application/zip")}
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            f"{url}/jobs",
            data=data,
            files=files,
            headers={"X-Worker-Token": token},
        )
        resp.raise_for_status()
        return resp.json()


async def open_tdata_on_vps(
    job_id: str,
    index: int,
    proxy: str,
    fingerprint: str | None = None,
    card_info: str | None = None,
) -> dict[str, Any]:
    url, token = _get_worker_config()
    payload: dict[str, Any] = {
        "job_id": job_id,
        "index": index,
        "proxy": proxy,
    }
    if fingerprint:
        payload["fingerprint"] = {"raw": fingerprint}
    if card_info:
        payload["card_info"] = card_info

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            f"{url}/open-tdata",
            json=payload,
            headers={"X-Worker-Token": token},
        )
        resp.raise_for_status()
        return resp.json()


async def get_job_status(job_id: str) -> dict:
    url, token = _get_worker_config()
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{url}/jobs/{job_id}",
            headers={"X-Worker-Token": token},
        )
        resp.raise_for_status()
        return resp.json()


# Совместимость со старым именем вызова
send_batch_to_vps = send_archive_to_vps
