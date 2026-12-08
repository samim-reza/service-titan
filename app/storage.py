"""Where agent profiles and finished calls are kept.

* Locally: JSON files under ``data/``.
* Hosted (Vercel): Upstash Redis over its REST API when ``KV_REST_API_URL`` / ``KV_REST_API_TOKEN``
  (or ``UPSTASH_REDIS_REST_URL`` / ``UPSTASH_REDIS_REST_TOKEN``) are set — function instances come
  and go, so anything kept on their disk is temporary. Without Redis a deployment falls back to
  files in ``/tmp``, which last only as long as the instance.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Protocol

import httpx

CALLS_KEPT = 200
CALL_TTL_SECONDS = 60 * 60 * 24 * 90
_ID_RE = re.compile(r"^[0-9a-f]{6,32}$")


class Storage(Protocol):
    persistent: bool
    kind: str

    async def get_json(self, key: str) -> Any: ...
    async def set_json(self, key: str, value: Any) -> None: ...
    async def save_call(self, call: dict[str, Any]) -> None: ...
    async def recent_calls(self, limit: int) -> list[dict[str, Any]]: ...
    async def get_call(self, call_id: str) -> dict[str, Any] | None: ...


class FileStorage:
    kind = "files"

    def __init__(self, directory: Path, *, persistent: bool = True) -> None:
        self.directory = directory
        self.persistent = persistent

    def _path(self, key: str) -> Path:
        return self.directory / f"{re.sub(r'[^a-z0-9_-]', '_', key.lower())}.json"

    async def get_json(self, key: str) -> Any:
        path = self._path(key)
        try:
            return json.loads(path.read_text()) if path.exists() else None
        except ValueError:
            return None

    async def set_json(self, key: str, value: Any) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        self._path(key).write_text(json.dumps(value, indent=2, default=str))

    async def save_call(self, call: dict[str, Any]) -> None:
        folder = self.directory / "calls"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{call['id']}.json").write_text(json.dumps(call, indent=2, default=str))

    async def recent_calls(self, limit: int) -> list[dict[str, Any]]:
        folder = self.directory / "calls"
        if not folder.exists():
            return []
        out = []
        for path in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
            try:
                out.append(json.loads(path.read_text()))
            except ValueError:
                continue
        return out

    async def get_call(self, call_id: str) -> dict[str, Any] | None:
        path = self.directory / "calls" / f"{call_id}.json"
        if not _ID_RE.match(call_id) or not path.exists():
            return None
        return json.loads(path.read_text())


class RedisRestStorage:
    """Upstash Redis through its REST API (one HTTPS request per command or pipeline)."""

    kind = "redis"
    persistent = True

    def __init__(self, url: str, token: str, *, prefix: str = "flo:", transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.url = url.rstrip("/")
        self.prefix = prefix
        self._client = httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=10.0, transport=transport)

    async def _command(self, *args: Any) -> Any:
        response = await self._client.post(self.url, json=[str(a) for a in args])
        response.raise_for_status()
        return response.json().get("result")

    async def _pipeline(self, *commands: list[Any]) -> list[Any]:
        response = await self._client.post(f"{self.url}/pipeline", json=[[str(a) for a in c] for c in commands])
        response.raise_for_status()
        return [item.get("result") for item in response.json()]

    async def get_json(self, key: str) -> Any:
        raw = await self._command("GET", self.prefix + key)
        return json.loads(raw) if raw else None

    async def set_json(self, key: str, value: Any) -> None:
        await self._command("SET", self.prefix + key, json.dumps(value, default=str))

    async def save_call(self, call: dict[str, Any]) -> None:
        key = f"{self.prefix}call:{call['id']}"
        await self._pipeline(
            ["SET", key, json.dumps(call, default=str), "EX", CALL_TTL_SECONDS],
            ["LPUSH", f"{self.prefix}calls", call["id"]],
            ["LTRIM", f"{self.prefix}calls", 0, CALLS_KEPT - 1],
        )

    async def recent_calls(self, limit: int) -> list[dict[str, Any]]:
        ids = await self._command("LRANGE", f"{self.prefix}calls", 0, max(0, limit - 1)) or []
        if not ids:
            return []
        values = await self._command("MGET", *[f"{self.prefix}call:{i}" for i in ids]) or []
        return [json.loads(v) for v in values if v]

    async def get_call(self, call_id: str) -> dict[str, Any] | None:
        if not _ID_RE.match(call_id):
            return None
        raw = await self._command("GET", f"{self.prefix}call:{call_id}")
        return json.loads(raw) if raw else None


def make_storage(*, data_dir: Path, redis_url: str, redis_token: str, hosted: bool) -> Storage:
    if redis_url and redis_token:
        return RedisRestStorage(redis_url, redis_token)
    return FileStorage(data_dir, persistent=not hosted)


__all__ = ["FileStorage", "RedisRestStorage", "Storage", "make_storage"]
