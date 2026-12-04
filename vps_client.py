import os
import httpx


def get_worker_config() -> tuple[str, str]:
    url = os.getenv("WORKER_URL", "").strip().rstrip("/")
    token = os.getenv("WORKER_TOKEN", "").strip()
    if not url or not token:
        raise RuntimeError("Не заданы WORKER_URL или WORKER_TOKEN в переменных Railway")
    return url, token


async def ping_worker() -> dict:
    url, token = get_worker_config()
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            f"{url}/health",
            headers={"X-Worker-Token": token},
        )
        resp.raise_for_status()
        return resp.json()


async def send_batch_to_vps(
    zip_bytes: bytes,
    filename: str,
    chat_id: int,
    callback_url: str | None = None,
) -> dict:
    url, token = get_worker_config()
    data = {"chat_id": str(chat_id)}
    if callback_url:
        data["callback_url"] = callback_url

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
