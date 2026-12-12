"""Read-only quota reporting for token-authenticated New API gateways."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx


def _points(value):
    return value if type(value) is int and 0 <= value <= 10**20 else None


def _units(value, divisor):
    points = _points(value)
    if points is None:
        return "未提供"
    if divisor is None:
        return f"{points:,} 额度点"
    return f"{Decimal(points) / Decimal(divisor):,.6f}".rstrip("0").rstrip(".") + " 站内余额单位"


class ApiQuotaStatus:
    """A cached query per provider, never a model turn or payment operation."""

    def __init__(self, origin: str, load_token: Callable[[], str], timezone: str, *, transport=None):
        self.origin = origin.rstrip("/")
        self.load_token = load_token
        self.transport = transport
        try:
            self.zone = ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            self.zone = ZoneInfo("UTC")
        self._lock = asyncio.Lock()
        self._cache = None

    async def render(self) -> str:
        async with self._lock:
            now = time.monotonic()
            if self._cache and now < self._cache[0]:
                return self._cache[1]
            try:
                token = self.load_token()
                async with httpx.AsyncClient(
                    base_url=self.origin, timeout=3, follow_redirects=False,
                    trust_env=False, transport=self.transport,
                ) as client:
                    limits, metadata = await asyncio.gather(
                        client.get("/api/usage/token/", headers={"Authorization": "Bearer " + token}),
                        client.get("/api/status"),
                        return_exceptions=True,
                    )
                    if isinstance(limits, httpx.Response) and limits.is_redirect:
                        if limits.headers.get("location") in ("/api/usage/token", self.origin + "/api/usage/token"):
                            limits = await client.get("/api/usage/token", headers={"Authorization": "Bearer " + token})
                seen = limits.json() if isinstance(limits, httpx.Response) and limits.status_code == 200 else {}
                data = seen.get("data") if isinstance(seen, dict) else None
                if not isinstance(data, dict) or data.get("object") != "token_usage":
                    raise ValueError("token usage not available")
                try:
                    site = metadata.json() if isinstance(metadata, httpx.Response) and metadata.status_code == 200 else {}
                except ValueError:
                    site = {}
                site_data = site.get("data") if isinstance(site, dict) else {}
                divisor = _points(site_data.get("quota_per_unit")) if isinstance(site_data, dict) else None
                text = self._format(data, divisor or None)
            except (OSError, RuntimeError, ValueError, httpx.HTTPError):
                text = "API 额度：暂未读到此渠道的令牌用量；未查询 Codex，未发模型请求。"
                ttl = 20
            else:
                ttl = 60
            self._cache = (time.monotonic() + ttl, text)
            return text

    def _format(self, data: dict, divisor: int | None) -> str:
        available = "不限令牌上限（不代表余额无限）" if data.get("unlimited_quota") is True else _units(data.get("total_available"), divisor)
        expiry = data.get("expires_at")
        expiration = "未提供"
        if type(expiry) in (int, float) and math.isfinite(expiry):
            if expiry in (-1, 0):
                expiration = "不设期限"
            elif 0 < expiry < 253402295999:
                expiration = datetime.fromtimestamp(expiry, self.zone).strftime("%Y-%m-%d %H:%M %Z")
        when = datetime.now(self.zone).strftime("%H:%M:%S %Z")
        return "\n".join((
            f"API 额度（当前令牌，{when} 查询）：",
            f"• 剩余：{available}",
            f"• 已用：{_units(data.get('total_used'), divisor)}",
            f"• 令牌到期：{expiration}",
            "• 账户钱包余额及充值换算：令牌接口未核实；不是 Codex 周额度。",
        ))
