import asyncio
import logging
from typing import Any

import httpx

log = logging.getLogger("agent.backend")


class BackendClient:
    def __init__(self, base_url: str, token: str, call_id: str) -> None:
        self._call_id = call_id
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), headers={"X-Internal-Token": token}, timeout=10)
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._sender: asyncio.Task[None] | None = None

    async def fetch_config(self) -> dict[str, Any]:
        resp = await self._request("GET", f"/internal/calls/{self._call_id}/config")
        return resp.json()

    def start(self) -> None:
        self._sender = asyncio.create_task(self._run())

    def send(self, *, entries: list[dict] | None = None, turns: list[dict] | None = None, **extra: Any) -> None:
        self._queue.put_nowait({"entries": entries or [], "turns": turns or [], **extra})

    async def complete(self, reason: str) -> None:
        self._queue.put_nowait(None)
        if self._sender:
            await self._sender
        try:
            await self._request("POST", f"/internal/calls/{self._call_id}/complete", json={"reason": reason})
        finally:
            await self._http.aclose()

    async def _run(self) -> None:
        while (payload := await self._queue.get()) is not None:
            try:
                await self._request("POST", f"/internal/calls/{self._call_id}/events", json=payload)
            except Exception:
                log.exception("dropping event batch after retries")

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        delay = 0.5
        for attempt in range(1, 6):
            try:
                resp = await self._http.request(method, path, **kwargs)
                if resp.status_code < 500:
                    resp.raise_for_status()
                    return resp
                log.warning("%s %s -> %s (attempt %d)", method, path, resp.status_code, attempt)
            except httpx.TransportError as exc:
                log.warning("%s %s failed: %s (attempt %d)", method, path, exc, attempt)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5)
        raise RuntimeError(f"{method} {path} failed after retries")
