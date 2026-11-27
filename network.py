from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import httpx
from maibot_sdk import Field, PluginConfigBase
from pydantic import model_validator


class NetworkConfig(PluginConfigBase):
    """控制代理、总时间预算和请求标识。"""

    proxy_mode: str = Field(
        default="env",
        pattern="^(env|direct|proxy_url)$",
        description="继承环境代理、直连或指定代理。",
        json_schema_extra={"label": "代理模式"},
    )
    proxy_url: str = Field(
        default="",
        description="指定代理模式下使用的 HTTP(S) 地址。",
        json_schema_extra={"label": "代理地址", "input_type": "password"},
    )
    total_timeout_seconds: float = Field(
        default=20,
        ge=1,
        le=120,
        description="含重试和回退的总时间预算，单位秒。",
        json_schema_extra={"label": "联网总限时"},
    )
    user_agent: str = Field(
        default="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        min_length=1,
        description="随请求发送给上游服务的 User-Agent。",
        json_schema_extra={"label": "请求标识"},
    )

    @model_validator(mode="after")
    def validate_proxy(self):
        if self.proxy_mode == "proxy_url":
            proxy = urlsplit(self.proxy_url)
            if proxy.scheme not in ("http", "https") or not proxy.hostname:
                raise ValueError("代理地址须使用 HTTP 或 HTTPS")
        return self

    def client(self):
        return httpx.AsyncClient(
            trust_env=self.proxy_mode == "env",
            proxy=self.proxy_url if self.proxy_mode == "proxy_url" else None,
        )


class NetworkFailure(ValueError):
    pass


def origin(url):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise NetworkFailure("invalid_address")
    return parts.scheme, parts.hostname.lower(), parts.port or (443 if parts.scheme == "https" else 80)


def retry_delay(value, *, fallback=0.25):
    if not value:
        return fallback
    try:
        return max(0, int(value))
    except ValueError:
        try:
            return max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return fallback


def verification_page(body):
    preview = body[:32768].lower()
    return any(
        marker in preview
        for marker in (
            b"cdn-cgi/challenge-platform",
            b"cf-chl-",
            b"<title>just a moment",
            b"<title>attention required",
            b"<title>access denied",
            b"<title>verify you are human",
        )
    )


async def read_endpoint(
    client, url, *, budget, max_bytes, headers=None, method="GET", payload=None, allow_not_modified=False
):
    allowed = origin(url)
    clock = asyncio.get_running_loop()
    deadline = clock.time() + budget
    current = url
    retried = False
    hops = 0
    async with asyncio.timeout_at(deadline):
        while True:
            wait = None
            try:
                async with client.stream(
                    method, current, headers=headers, json=payload, follow_redirects=False, timeout=budget
                ) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        destination = urljoin(current, response.headers.get("location", ""))
                        if (
                            not response.headers.get("location")
                            or origin(destination) != allowed
                            or hops >= 4
                            or method != "GET"
                        ):
                            raise NetworkFailure("redirect_denied")
                        hops += 1
                        current = destination
                        continue
                    if response.status_code == 304 and allow_not_modified:
                        return 304, b"", response.headers
                    if response.status_code in (429, 502, 503, 504) and method == "GET" and not retried:
                        wait = retry_delay(response.headers.get("Retry-After"))
                    if wait is None or clock.time() + wait >= deadline:
                        response.raise_for_status()
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(data) + len(chunk) > max_bytes:
                                raise NetworkFailure("too_large")
                            data.extend(chunk)
                        return response.status_code, bytes(data), response.headers
            except (httpx.TransportError, httpx.TimeoutException):
                if method != "GET" or retried:
                    raise
                wait = 0.25
            if clock.time() + wait >= deadline:
                raise NetworkFailure("timeout")
            retried = True
            await asyncio.sleep(wait)
