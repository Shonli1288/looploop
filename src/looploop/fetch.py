"""链接抓取：httpx 拉取 + trafilatura 提取正文，失败时降级。

SSRF 基本防护：只允许 http/https；解析域名后拒绝内网、回环、链路本地、
保留与组播地址；重定向逐跳重新校验。
"""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx

_X_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com"}
_X_RESERVED = {
    "home", "explore", "notifications", "messages", "search", "settings",
    "i", "intent", "share", "login", "signup", "hashtag",
}
_URL_RE = re.compile(r"^https?://[^\s]+$", re.IGNORECASE)
_USER_AGENT = "Mozilla/5.0 (compatible; Looploop/0.1; +https://github.com/Shonli1288/looploop)"


@dataclass
class FetchResult:
    source_type: str  # web_link / x_post
    title: str
    content: str
    author: str | None = None
    ok: bool = True
    error: str = ""


def is_single_url(text: str) -> bool:
    return bool(_URL_RE.match(text.strip()))


def x_author(url: str) -> str | None:
    """从 x.com/<handle>/status/<id> 提取作者 handle。"""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in _X_HOSTS:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if parts and parts[0].lower() not in _X_RESERVED:
        return parts[0]
    return None


def classify_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    return "x_post" if host in _X_HOSTS else "web_link"


def _resolve_ips(hostname: str) -> list[str]:
    infos = socket.getaddrinfo(hostname, None)
    return sorted({info[4][0] for info in infos})


def validate_public_url(url: str, resolver=_resolve_ips) -> None:
    """校验 URL 可安全抓取，不安全时抛 ValueError。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("只支持 http/https 链接")
    host = parsed.hostname
    if not host:
        raise ValueError("链接缺少域名")
    if host.lower() in ("localhost",) or host.lower().endswith(".local"):
        raise ValueError("拒绝抓取本地地址")
    try:
        ips = [ipaddress.ip_address(host)]
    except ValueError:
        ips = [ipaddress.ip_address(ip) for ip in resolver(host)]
    if not ips:
        raise ValueError("域名无法解析")
    for ip in ips:
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ValueError("拒绝抓取内网地址")


class _MetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self.description = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (attr.get("property") or attr.get("name") or "").lower()
            if key in ("og:title", "twitter:title") and attr.get("content"):
                self.title = attr["content"].strip()
            elif key in ("og:description", "twitter:description", "description") and attr.get(
                "content"
            ):
                self.description = attr["content"].strip()

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title and not self.title:
            self.title = data.strip()


def extract_from_html(html: str) -> tuple[str, str]:
    """返回 (标题, 正文)。trafilatura 提取正文，失败时退回 meta 描述。"""
    parser = _MetaParser()
    try:
        parser.feed(html)
    except Exception:  # noqa: BLE001, S110 meta 解析失败不阻断提取
        pass
    title, content = parser.title, ""
    try:
        import trafilatura

        extracted = trafilatura.extract(html, include_comments=False) or ""
        content = extracted.strip()
        if not title:
            meta = trafilatura.extract_metadata(html)
            if meta and meta.title:
                title = meta.title.strip()
    except Exception:  # noqa: BLE001 trafilatura 失败退回 meta 描述
        content = ""
    if not content:
        content = parser.description
    return title, content


def fetch_url(
    url: str,
    *,
    client: httpx.Client | None = None,
    resolver=_resolve_ips,
    max_redirects: int = 3,
) -> FetchResult:
    """抓取链接并提取标题/正文。任何失败都降级返回 ok=False，不抛异常。"""
    source_type = classify_url(url)
    author = x_author(url)
    fallback_title = f"@{author} 的帖子" if author else url
    own_client = client is None
    client = client or httpx.Client(timeout=15.0, follow_redirects=False)
    try:
        current = url
        for _ in range(max_redirects + 1):
            validate_public_url(current, resolver=resolver)
            resp = client.get(current, headers={"User-Agent": _USER_AGENT})
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    break
                current = urljoin(current, location)
                continue
            resp.raise_for_status()
            title, content = extract_from_html(resp.text)
            if source_type == "x_post" and not content:
                return FetchResult(
                    source_type, title or fallback_title, "", author,
                    ok=False, error="X 页面未能提取正文，已只保存链接，可手动补充内容",
                )
            return FetchResult(
                source_type, title or fallback_title, content, author,
                ok=bool(content),
                error="" if content else "未能提取正文，已只保存链接",
            )
        return FetchResult(source_type, fallback_title, "", author,
                           ok=False, error="重定向次数过多，已只保存链接")
    except Exception as exc:  # noqa: BLE001 抓取失败一律降级，不阻断入库
        return FetchResult(source_type, fallback_title, "", author,
                           ok=False, error=f"抓取失败（{exc}），已只保存链接")
    finally:
        if own_client:
            client.close()
