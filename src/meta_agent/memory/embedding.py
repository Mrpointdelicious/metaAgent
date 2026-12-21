"""
创建日期：2026-12-17
文件功能：患者自述的受控向量编码。请求体、响应和任务都不进入运行归档。
"""

import asyncio
import json
import math
from ipaddress import ip_address
from time import monotonic

import httpx

from meta_agent.contracts import fingerprint
from meta_agent.memory.health import HealthScope, embedding_allowed
from meta_agent.memory.schemas import PreferenceError

_SILICONFLOW = httpx.URL("https://api.siliconflow.cn/v1/embeddings")
_COOLDOWN_SECONDS = 60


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
        self._api_key = settings.patient_embedding_api_key
        key = self._api_key.get_secret_value()
        # 凭据只允许发往指定端点。配置不完整时由容器停用 P2，保留 P1。
        if (key or self.url.host == _SILICONFLOW.host) and (
            self.url != _SILICONFLOW or not key or not all("!" <= c <= "~" for c in key)
        ):
            raise ValueError("invalid patient embedding authentication")
        self._paused_until = 0.0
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

    @property
    def paused(self) -> bool:
        return monotonic() < self._paused_until

    async def _encode(self, texts: list[str]) -> list[list[float]]:
        if self.paused:
            raise PreferenceError("embedding_unavailable")
        headers = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key.get_secret_value()}"
        try:
            # 不复用业务请求头或归档客户端，密钥仅附着在本次请求上。
            async with self._client.stream(
                "POST",
                self.url,
                headers=headers,
                json={"model": self.model, "input": texts},
                follow_redirects=False,
                timeout=self.timeout,
            ) as response:
                if response.status_code in (401, 402, 403, 429):
                    self._paused_until = monotonic() + _COOLDOWN_SECONDS
                    raise ValueError
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 4096 + 48 * self.dim * len(texts):
                        raise ValueError
            body = json.loads(raw)
            # 供应商可能用 HTTP 200 或 4xx 返回账户错误，查询和补索引共享冷却期。
            if isinstance(body, dict) and body.get("code") in (30001, "30001"):
                self._paused_until = monotonic() + _COOLDOWN_SECONDS
                raise ValueError
            response.raise_for_status()
            return _vectors(body, len(texts), self.dim)
        except (httpx.HTTPError, ValueError, OverflowError, RecursionError):
            raise PreferenceError("embedding_unavailable") from None

    async def query(self, text: str) -> list[float]:
        if not text.strip() or self._queries.locked():
            raise PreferenceError("embedding_unavailable")
        async with self._queries, asyncio.timeout(self.timeout):
            return (await self._encode([text]))[0]

    async def backfill(self, scope: HealthScope, authorize) -> int:
        """Only process a short batch within the caller's authorized request lifetime."""
        if self.paused or not isinstance(scope, HealthScope) or self._indexing.locked():
            return 0
        async with self._indexing, asyncio.timeout(self.timeout):
            if await authorize() != scope:
                return 0
            rows = await self.repository.missing(scope, self.model_key, limit=3)
            rows = [row for row in rows if embedding_allowed(row.item.statement)]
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
