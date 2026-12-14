from __future__ import annotations

import asyncio
import ipaddress
import socket
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

import httpx
from maibot_sdk import Field, PluginConfigBase
from pydantic import model_validator


class NetworkConfig(PluginConfigBase):
    """控制代理模式、总时间预算与请求标识，默认自动继承当前环境设置。"""

    __ui_label__ = "网络与代理"
    __ui_icon__ = "globe"
    __ui_order__ = 85

    proxy_mode: Literal["env", "direct", "proxy_url"] = Field(
        default="env",
        description="选择跟随系统代理、直接连接，还是手动指定代理地址。",
        json_schema_extra={
            "label": "代理模式",
            "order": 1,
            "enum_labels": {
                "env": "env（跟随系统或容器代理）",
                "direct": "direct（直连不走代理）",
                "proxy_url": "proxy_url（手动指定代理）",
            },
            "hint": "国内或容器环境如果已配置系统代理，保持默认 env 即可自动继承。",
        },
    )
    proxy_url: str = Field(
        default="",
        description="手动指定代理时使用的 HTTP(S) 代理地址。",
        json_schema_extra={
            "label": "代理地址",
            "order": 2,
            "depends_on": "proxy_mode",
            "depends_value": "proxy_url",
            "placeholder": "填 HTTP(S) 代理地址，例如 http://127.0.0.1:7890",
            "hint": "仅在选择 proxy_url 模式时生效；若包含账号密码，仅保存在本地配置里。",
        },
    )
    total_timeout_seconds: float = Field(
        default=20,
        ge=1,
        le=120,
        description="含自动重试与备用源切换在内的单次任务总限时（秒）。",
        json_schema_extra={
            "label": "联网总限时",
            "order": 3,
            "hint": "单位：秒（默认 20 秒）。到点会整体结束，避免连续切换备用源时无限等待。",
        },
    )
    user_agent: str = Field(
        default="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        min_length=1,
        description="发起请求时携带的浏览器 User-Agent 标识。",
        json_schema_extra={
            "label": "请求标识",
            "order": 4,
            "placeholder": "默认使用常见浏览器标识，一般无需改动",
            "hint": "部分站点会拦截脚本默认请求头，保留常见浏览器标识即可。",
        },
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


class UnsafeTarget(ValueError):
    pass


def public_host(host):
    host = host.rstrip(".").lower()
    if (
        "%" in host
        or host == "localhost"
        or host.endswith((".localhost", ".local", ".internal", ".home", ".lan"))
    ):
        raise UnsafeTarget("禁止访问本地或内网地址")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise UnsafeTarget("禁止访问本地名称") from None
        return
    if (
        not address.is_global
        or address.is_multicast
        or (getattr(address, "ipv4_mapped", None) and not address.ipv4_mapped.is_global)
    ):
        raise UnsafeTarget("禁止访问非公网地址")


def public_proxy(url):
    """Select an environment proxy using the hostname before DNS pinning."""
    parts = urlsplit(url)
    proxies = getproxies_environment()
    if proxy_bypass_environment(parts.netloc, proxies):
        return None
    proxy = proxies.get(parts.scheme) or proxies.get("all")
    return f"http://{proxy}" if proxy and "://" not in proxy else proxy


async def pinned_url(url):
    parsed = urlsplit(url)
    origin(url)
    public_host(parsed.hostname)
    host = parsed.hostname
    records = await asyncio.to_thread(
        socket.getaddrinfo,
        host,
        parsed.port or (443 if parsed.scheme == "https" else 80),
        type=socket.SOCK_STREAM,
    )
    if not records:
        raise ValueError("域名没有可用公网地址")
    for record in records:
        public_host(record[4][0])
    address = records[0][4][0]
    authority = f"[{address}]" if ":" in address else address
    if parsed.port:
        authority += f":{parsed.port}"
    # Connect to the validated IP to prevent a second DNS lookup/rebinding, retaining TLS SNI and Host.
    return urlunsplit((parsed.scheme, authority, parsed.path, parsed.query, "")), parsed.netloc, host


def public_client(config, url):
    proxy = (
        public_proxy(url)
        if config.proxy_mode == "env"
        else config.proxy_url
        if config.proxy_mode == "proxy_url"
        else None
    )
    if proxy:
        return httpx.AsyncClient(proxy=proxy, trust_env=config.proxy_mode == "env"), proxy
    return httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(trust_env=config.proxy_mode == "env")), None


def pinned_request(authority, hostname, proxy):
    # CONNECT targets the validated IP. The original hostname is still used to verify TLS.
    async def restore_tunnel_hostname(event, info):
        if event == "proxy.start_tls.started":
            info["server_hostname"] = hostname

    extensions = (
        {"trace": restore_tunnel_hostname}
        if proxy and urlsplit(proxy).scheme in ("http", "https", "")
        else {"sni_hostname": hostname}
    )
    return {"Host": authority, "Connection": "close"}, extensions


@asynccontextmanager
async def endpoint_stream(client, method, url, headers, payload, budget, public_config):
    if public_config is None:
        async with client.stream(
            method, url, headers=headers, json=payload, follow_redirects=False, timeout=budget
        ) as response:
            yield response
        return
    pinned, authority, hostname = await pinned_url(url)
    redirected, proxy = public_client(public_config, url)
    async with redirected:
        pinned_headers, extensions = pinned_request(authority, hostname, proxy)
        async with redirected.stream(
            "GET",
            pinned,
            headers={"User-Agent": public_config.user_agent, **pinned_headers},
            extensions=extensions,
            follow_redirects=False,
            timeout=budget,
        ) as response:
            yield response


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
    client,
    url,
    *,
    budget,
    max_bytes,
    headers=None,
    method="GET",
    payload=None,
    allow_not_modified=False,
    public_redirects=None,
):
    allowed = origin(url)
    clock = asyncio.get_running_loop()
    deadline = clock.time() + budget
    current = url
    retried = False
    hops = 0
    public_config = None
    can_redirect = public_redirects is not None and all(
        name.lower() in {"user-agent", "if-none-match", "if-modified-since"} for name in (headers or {})
    )
    async with asyncio.timeout_at(deadline):
        while True:
            wait = None
            try:
                async with endpoint_stream(
                    client, method, current, headers, payload, budget, public_config
                ) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        destination = urljoin(current, response.headers.get("location", ""))
                        if not response.headers.get("location") or hops >= 4 or method != "GET":
                            raise NetworkFailure("redirect_denied")
                        target = origin(destination)
                        if origin(current)[0] == "https" and target[0] == "http":
                            raise NetworkFailure("redirect_denied")
                        if target != allowed:
                            if not can_redirect:
                                raise NetworkFailure("redirect_denied")
                            public_config = public_redirects
                        hops += 1
                        current = destination
                        continue
                    if response.status_code == 304 and allow_not_modified and public_config is None:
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
                        metadata = response.headers
                        if public_config is not None:
                            # Validators belong to the final URL, never to the configured origin.
                            metadata = httpx.Headers(metadata)
                            metadata.pop("etag", None)
                            metadata.pop("last-modified", None)
                        return response.status_code, bytes(data), metadata
            except (httpx.TransportError, httpx.TimeoutException):
                if method != "GET" or retried:
                    raise
                wait = 0.25
            if clock.time() + wait >= deadline:
                raise NetworkFailure("timeout")
            retried = True
            await asyncio.sleep(wait)
