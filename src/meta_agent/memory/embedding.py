"""
创建日期：2026-12-17
文件功能：患者自述的受控向量编码。请求体、响应和任务都不进入运行归档。
"""

import asyncio
import json
import math
from ipaddress import ip_address

import httpx

from meta_agent.contracts import fingerprint
from meta_agent.memory.health import HealthScope
from meta_agent.memory.schemas import PreferenceError


def _internal(host: str) -> bool:
    try:
        ip = ip_address(host)
    except ValueError:
        return ("." not in host and not host.isnumeric()) or host.endswith((".local", ".internal"))
    return ip.is_loopback or (ip.is_private and not ip.is_unspecified and not ip.is_link_local)


def _endpoint(raw: str) -> httpx.URL:
    url = httpx.URL(raw)
    if (
        not url.host
        or url.userinfo
        or url.fragment
        or url.query
        or not (url.scheme == "https" or (url.scheme == "http" and _internal(url.host)))
    ):
        raise ValueError("invalid patient embedding endpoint")
    return url


def _vectors(body, count: int, dim: int) -> list[list[float]]:
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or len(data) != count:
        raise ValueError
    # Batch responses may be reordered. Never associate a vector with another statement.
    vectors = {}
    for row in data:
        if not isinstance(row, dict):
            raise ValueError
        index = row.get("index", 0 if count == 1 else None)
        if type(index) is not int or index not in range(count) or index in vectors:
            raise ValueError
        vector = row.get("embedding")
        if not isinstance(vector, list) or len(vector) != dim or not any(vector):
            raise ValueError
        if not all(type(n) in (float, int) and math.isfinite(n) for n in vector):
            raise ValueError
        vectors[index] = [float(n) for n in vector]
    return [vectors[i] for i in range(count)]


class EmbeddingService:
    """One shared client and separate limits for online requests and opportunistic indexing."""

    def __init__(self, repository, settings, *, client=None):
        self.repository = repository
        self.url = _endpoint(settings.patient_embedding_url)
        self.model = settings.patient_embedding_model
        self.dim = settings.patient_embedding_dim
        self.timeout = settings.patient_embedding_timeout_seconds
        self.model_key = fingerprint(
            [self.model, settings.patient_embedding_revision, self.dim, "plain-text-v1"]
        )
        self._queries = asyncio.Semaphore(2)
        self._indexing = asyncio.Lock()
        self._owned = client is None
        self._client = client or httpx.AsyncClient(trust_env=False, follow_redirects=False)

    async def close(self):
        if self._owned:
            await self._client.aclose()

    async def _encode(self, texts: list[str]) -> list[list[float]]:
        try:
            # Only the configured endpoint receives the texts. No trace wrapper or credentials.
            async with self._client.stream(
                "POST",
                self.url,
                json={"model": self.model, "input": texts},
                follow_redirects=False,
                timeout=self.timeout,
            ) as response:
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 4096 + 48 * self.dim * len(texts):
                        raise ValueError
            return _vectors(json.loads(raw), len(texts), self.dim)
        except (httpx.HTTPError, ValueError, OverflowError, RecursionError):
            raise PreferenceError("embedding_unavailable") from None

    async def query(self, text: str) -> list[float]:
        if not text.strip() or self._queries.locked():
            raise PreferenceError("embedding_unavailable")
        async with self._queries, asyncio.timeout(self.timeout):
            return (await self._encode([text]))[0]

    async def backfill(self, scope: HealthScope, authorize) -> int:
        """Only process a short batch within the caller's authorized request lifetime."""
        if not isinstance(scope, HealthScope) or self._indexing.locked():
            return 0
        async with self._indexing, asyncio.timeout(self.timeout):
            if await authorize() != scope:
                return 0
            rows = await self.repository.missing(scope, self.model_key, limit=3)
            if not rows or await authorize() != scope:
                return 0
            vectors = await self._encode([row.item.statement for row in rows])
            written = 0
            for row, vector in zip(rows, vectors, strict=True):
                if await authorize() != scope:
                    break
                if await self.repository.index(scope, row, self.model_key, vector):
                    written += 1
            return written
