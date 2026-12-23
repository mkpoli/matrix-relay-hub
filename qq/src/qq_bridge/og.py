"""Fetch Open Graph metadata and preview images for links sent to QQ.

QQ groups drop or mangle Open Graph previews for many web pages. The bridge
reads a link's HTML head, formats a compact text summary, and downloads its
preview image for the QQ group only.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from html.parser import HTMLParser
import ipaddress
import logging
import re
import socket
import urllib.parse

import aiohttp
import aiohttp.abc
import aiohttp.resolver

from . import twitter

log = logging.getLogger(__name__)

USER_AGENT = "matrix-relay-hub-qq/1 (+https://github.com/mkpoli/matrix-relay-hub)"
FETCH_TIMEOUT = aiohttp.ClientTimeout(total=12)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=30)
MAX_HTML = 256 * 1024
MAX_IMAGE = 20 * 1024 * 1024
MAX_REDIRECTS = 5

MAX_TITLE = 200
MAX_DESCRIPTION = 350
MAX_SITE_NAME = 80

_CJK_URL_STOP = "，。、；：！？（）【】《》「」『』〈〉〔〕“”‘’…—～"
URL_RE = re.compile(r"https?://[^\s<>\"'`" + _CJK_URL_STOP + r"]+")
URL_TRAIL = ".,;:!?*`。、，"
CLOSING_PAIRS = {")": "(", "]": "[", "}": "{"}
HTML_CONTENT_TYPES = ("text/html", "application/xhtml+xml")
UNSUPPORTED_IMAGE_TYPES = frozenset({"image/svg+xml"})
NON_HTML_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".svg",
        ".avif",
        ".mp4",
        ".mov",
        ".webm",
        ".mkv",
        ".avi",
        ".mp3",
        ".wav",
        ".ogg",
        ".flac",
        ".m4a",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".pdf",
        ".apk",
        ".exe",
        ".dmg",
        ".iso",
    }
)
BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
BLOCKED_HOSTS = frozenset({"localhost"})
# Client-side fragment redirectors whose HTML head only serves a generic landing card.
SKIPPED_OG_DOMAINS = ("matrix.to",)


@dataclass(frozen=True)
class Card:
    url: str
    title: str
    description: str
    site_name: str
    image: str | None


def _strip_url_trail(raw: str) -> str:
    while raw:
        last = raw[-1]
        if last in URL_TRAIL:
            raw = raw[:-1]
            continue
        opener = CLOSING_PAIRS.get(last)
        if opener is not None and raw.count(last) > raw.count(opener):
            raw = raw[:-1]
            continue
        break
    return raw


def normalize_domain(domain: str) -> str:
    return domain.strip().lower().strip(".")


def host_matches(host: str, patterns: tuple[str, ...]) -> bool:
    normalized = host.strip().lower().rstrip(".")
    for pattern in patterns:
        cleaned = normalize_domain(pattern)
        if not cleaned:
            continue
        if normalized == cleaned or normalized.endswith(f".{cleaned}"):
            return True
    return False


def normalize_url_key(url: str) -> str:
    """Canonical deduplication key for a URL (lowercase host, no fragment)."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return url
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    if ":" in host:
        netloc = f"[{host}]" if (port is None or default_port) else f"[{host}]:{port}"
    else:
        netloc = host if (port is None or default_port) else f"{host}:{port}"
    path = parts.path or "/"
    return urllib.parse.urlunsplit((scheme, netloc, path, parts.query, ""))


def find(
    text: str,
    *,
    skip_twitter: bool = True,
    allow_domains: tuple[str, ...] = (),
    deny_domains: tuple[str, ...] = (),
) -> list[str]:
    """Distinct public HTTP(S) links in `text`, in reading order."""
    urls: list[str] = []
    seen: set[str] = set()
    for match in URL_RE.finditer(text or ""):
        raw = _strip_url_trail(match.group(0))
        if not raw:
            continue
        try:
            parts = urllib.parse.urlsplit(raw)
            _ = parts.port
        except ValueError:
            continue
        if parts.scheme.lower() not in ("http", "https"):
            continue
        if parts.username is not None or parts.password is not None:
            continue
        host = (parts.hostname or "").lower().rstrip(".")
        if not _is_public_host_syntax(host):
            continue
        if skip_twitter and twitter.find(raw):
            continue
        if host_matches(host, SKIPPED_OG_DOMAINS):
            continue
        if allow_domains and not host_matches(host, allow_domains):
            continue
        if deny_domains and host_matches(host, deny_domains):
            continue
        lower_path = parts.path.lower()
        if any(lower_path.endswith(suffix) for suffix in NON_HTML_SUFFIXES):
            continue
        key = normalize_url_key(raw)
        if key in seen:
            continue
        seen.add(key)
        urls.append(raw)
    return urls


def _is_public_ip(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


def _is_public_host_syntax(host: str) -> bool:
    if not host:
        return False
    lower = host.lower().rstrip(".")
    if lower in BLOCKED_HOSTS or lower.endswith(BLOCKED_HOST_SUFFIXES):
        return False
    try:
        ip = ipaddress.ip_address(lower)
    except ValueError:
        # Reject single-label hostnames (e.g. Docker service names like "synapse").
        return "." in lower
    return _is_public_ip(ip)


async def _resolve_public_host(host: str, port: int) -> bool:
    """Resolve `host` and confirm every returned address is globally routable."""
    if not _is_public_host_syntax(host):
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as exc:
        log.debug("cannot resolve %s: %s", host, exc)
        return False
    if not infos:
        return False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            return False
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            return False
        if not _is_public_ip(ip):
            log.debug("blocked non-public IP %s for host %s", raw_ip, host)
            return False
    return True


class _PublicResolver(aiohttp.abc.AbstractResolver):
    """Resolver that validates every DNS answer is globally routable before connect."""

    def __init__(self, inner: aiohttp.abc.AbstractResolver | None = None) -> None:
        self._inner = inner or aiohttp.resolver.DefaultResolver()

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[aiohttp.abc.ResolveResult]:
        if not _is_public_host_syntax(host):
            raise OSError(f"blocked non-public host {host}")
        results = await self._inner.resolve(host, port, family)
        if not results:
            raise OSError(f"no DNS results for {host}")
        for entry in results:
            raw_ip = str(entry["host"]).split("%", 1)[0]
            try:
                ip = ipaddress.ip_address(raw_ip)
            except ValueError as exc:
                raise OSError(f"invalid resolved IP for {host}") from exc
            if not _is_public_ip(ip):
                log.debug("blocked non-public IP %s for host %s", raw_ip, host)
                raise OSError(f"blocked non-public IP for {host}")
        return results

    async def close(self) -> None:
        await self._inner.close()


@contextlib.asynccontextmanager
async def _request_session(session: aiohttp.ClientSession | None):
    """Use a DNS-pinned public-only connector for real HTTP requests."""
    if session is not None and not isinstance(session, aiohttp.ClientSession):
        yield session
        return
    connector = aiohttp.TCPConnector(resolver=_PublicResolver(), use_dns_cache=False)
    async with aiohttp.ClientSession(connector=connector, trust_env=False) as pinned:
        yield pinned


async def _validate_url(url: str, *, resolve_dns: bool = True) -> str | None:
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if parts.username is not None or parts.password is not None:
        return None
    host = parts.hostname
    if not host or not _is_public_host_syntax(host):
        return None
    if resolve_dns and not await _resolve_public_host(host, port):
        return None
    return url


def _clean_text(value: str, limit: int) -> str:
    collapsed = " ".join(value.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


class _HeadParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self._in_head = True
        self._in_title = False
        self._title_parts: list[str] = []

    @property
    def title(self) -> str:
        return "".join(self._title_parts).strip()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower == "body":
            self._in_head = False
            self._in_title = False
            return
        if not self._in_head:
            return
        if lower == "title":
            self._in_title = True
            return
        if lower != "meta":
            return
        values = {k.lower(): (v or "") for k, v in attrs}
        key = (values.get("property") or values.get("name") or "").strip().lower()
        content = values.get("content")
        if key and content is not None:
            cleaned = content.strip()
            if cleaned and key not in self.meta:
                self.meta[key] = cleaned

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower == "title":
            self._in_title = False
        elif lower == "head":
            self._in_head = False
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_head and self._in_title:
            self._title_parts.append(data)


def parse(html_text: str, page_url: str) -> Card | None:
    """Extract an Open Graph / Twitter / meta preview card from HTML."""
    parser = _HeadParser()
    parser.feed(html_text)
    meta = parser.meta

    og_title = meta.get("og:title") or meta.get("twitter:title") or ""
    og_description = (
        meta.get("og:description")
        or meta.get("twitter:description")
        or ""
    )
    meta_description = meta.get("description") or ""
    site_name = meta.get("og:site_name") or ""
    raw_image = (
        meta.get("og:image:secure_url")
        or meta.get("og:image")
        or meta.get("og:image:url")
        or meta.get("twitter:image")
        or meta.get("twitter:image:src")
        or ""
    )

    has_social_meta = bool(og_title or og_description or raw_image or site_name)
    html_title = parser.title

    # Avoid noisy previews on plain pages or login walls that only expose <title>.
    if not has_social_meta and not (html_title and meta_description):
        return None

    title = _clean_text(og_title or html_title, MAX_TITLE)
    description = _clean_text(og_description or meta_description, MAX_DESCRIPTION)
    site_name = _clean_text(site_name, MAX_SITE_NAME)

    image: str | None = None
    if raw_image:
        resolved = urllib.parse.urljoin(page_url, raw_image)
        try:
            parts = urllib.parse.urlsplit(resolved)
        except ValueError:
            parts = None
        if parts is not None and parts.scheme.lower() in ("http", "https") and parts.hostname:
            image = resolved

    if not (title or description or image):
        return None

    return Card(
        url=page_url,
        title=title,
        description=description,
        site_name=site_name,
        image=image,
    )


_TEXT_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]}" + _CJK_URL_STOP + r"]+")


def ascii_url(url: str) -> str:
    """Percent-encode non-ASCII characters in URL path/query/fragment (and IDNA-encode host)
    so QQ highlights the entire link as clickable instead of breaking at CJK characters."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    try:
        host.encode("ascii")
        netloc = parts.netloc
    except UnicodeEncodeError:
        ascii_host = host.encode("idna").decode("ascii")
        netloc = parts.netloc.replace(host, ascii_host, 1)
    path = urllib.parse.quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
    query = urllib.parse.quote(parts.query, safe="=&/:@!$'()*+,;-._~%?")
    fragment = urllib.parse.quote(parts.fragment, safe="/:@!$&'()*+,;=-._~%?")
    return urllib.parse.urlunsplit((parts.scheme, netloc, path, query, fragment))


def encode_urls_in_text(text: str) -> str:
    """Percent-encode non-ASCII characters inside any http(s) URLs in text sent to QQ."""
    if not text or ("http://" not in text and "https://" not in text):
        return text
    return _TEXT_URL_RE.sub(lambda m: ascii_url(m.group(0)), text)


def format_card(card: Card) -> str:
    """Format an OG card as a compact QQ embed block distinct from [M]/[D]/[T] bridge headers."""
    host = (urllib.parse.urlsplit(card.url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    label = card.site_name or host or "Link"
    if card.title and card.title.lower() != label.lower():
        head = f"🔗 {card.title} · {label}"
    else:
        head = f"🔗 {label}"
    lines = [head]
    if card.description and card.description != card.title:
        for line in card.description.splitlines():
            line = line.strip()
            if line:
                lines.append(f"▎ {line}")
    lines.append(ascii_url(card.url))
    return "\n".join(lines).strip()


_IDS_PATH_UNSAFE = frozenset("/?#%")


def _rewrite_fetch_url(url: str) -> str:
    """Rewrite hash-fragment URLs for known SPA routes that expose path-based OG endpoints.

    HTTP servers never receive URL fragments, so `https://ids.mkpo.li/#%E2%BF%B5...` would
    otherwise fetch the generic homepage card instead of the per-IDS preview.
    """
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if host == "ids.mkpo.li" and parts.path in ("", "/") and not parts.query and parts.fragment:
        decoded = urllib.parse.unquote(parts.fragment)
        if any(ch in _IDS_PATH_UNSAFE for ch in decoded):
            encoded = urllib.parse.quote(decoded, safe="")
            return f"https://ids.mkpo.li/?ids={encoded}"
        return f"https://ids.mkpo.li/{parts.fragment}"
    return url


_LOCALE_ROOT_RE = re.compile(
    r"(?:en|ja|ko(?:-kore)?|vi(?:-hani)?|zh(?:-(?:hans|hant|cn|tw|hk))?)", re.IGNORECASE
)


_GITHUB_ISSUE_OR_PR_PATH_RE = re.compile(r"^/[^/]+/[^/]+/(?:issues|pull)/\d+(?:/.*)?$")


def is_github_issue_or_pr_url(url: str) -> bool:
    """Return True when url points to a GitHub issue or pull request page."""
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in ("github.com", "www.github.com"):
        return False
    return bool(_GITHUB_ISSUE_OR_PR_PATH_RE.match(parts.path or ""))


_DEFAULT_OG_IMAGE_RE = re.compile(
    r"^(?:(?:"
    + _LOCALE_ROOT_RE.pattern
    + r")/)?(?:(?:assets|images|img|static|og|card)/)?"
    r"(?:og(?:[-_](?:image|default|home|card|banner))?|default(?:[-_]og)?|home|social(?:[-_]card)?)"
    r"\.(?:png|jpe?g|webp|gif|svg)$",
    re.IGNORECASE,
)

_STATIC_SECTION_OG_IMAGE_RE = re.compile(
    r"^(?:(?:og|card)/"
    + _LOCALE_ROOT_RE.pattern
    + r"|"
    + _LOCALE_ROOT_RE.pattern
    + r"/(?:og|card))/"
    r"[a-z][a-z0-9_-]*\.(?:png|jpe?g|webp|gif|svg)$",
    re.IGNORECASE,
)


def is_homepage_url(url: str) -> bool:
    """Return True when url points to a site root or bare locale homepage (no subpage/query/fragment)."""
    parts = urllib.parse.urlsplit(url)
    if parts.query or parts.fragment:
        return False
    seg = parts.path.strip("/")
    return not seg or bool(_LOCALE_ROOT_RE.fullmatch(seg))


def is_static_og_image_url(url: str) -> bool:
    """Return True when an og:image URL points to a static site-wide or section card."""
    parts = urllib.parse.urlsplit(url)
    if parts.query:
        params = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if any(k.lower() not in ("v", "ver", "version", "t", "cb", "hash") for k, _ in params):
            return False
    seg = parts.path.strip("/")
    return bool(
        seg
        and (
            _DEFAULT_OG_IMAGE_RE.fullmatch(seg)
            or _STATIC_SECTION_OG_IMAGE_RE.fullmatch(seg)
        )
    )


async def fetch(
    session: aiohttp.ClientSession | None,
    url: str,
    *,
    skip_twitter: bool = True,
    allow_domains: tuple[str, ...] = (),
    deny_domains: tuple[str, ...] = (),
    skip_homepage_image_domains: tuple[str, ...] = (),
) -> Card | None:
    """Fetch a public HTML page and return its parsed OG card, or None."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
    }
    use_pinned = session is None or isinstance(session, aiohttp.ClientSession)
    current = _rewrite_fetch_url(url)
    try:
        async with _request_session(session) as client:
            for _ in range(MAX_REDIRECTS + 1):
                if await _validate_url(current, resolve_dns=not use_pinned) is None:
                    log.debug("OG fetch blocked non-public URL %s", current)
                    return None
                host = (urllib.parse.urlsplit(current).hostname or "").lower().rstrip(".")
                if skip_twitter and twitter.find(current):
                    return None
                if host_matches(host, SKIPPED_OG_DOMAINS):
                    return None
                if allow_domains and not host_matches(host, allow_domains):
                    return None
                if deny_domains and host_matches(host, deny_domains):
                    return None
                async with client.get(
                    current, headers=headers, timeout=FETCH_TIMEOUT, allow_redirects=False
                ) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.headers.get("location", "").strip()
                        if not location:
                            return None
                        current = urllib.parse.urljoin(current, location)
                        continue
                    if response.status != 200:
                        log.debug("OG fetch returned %s for %s", response.status, current)
                        return None
                    raw_type = response.headers.get("content-type", "")
                    content_type = raw_type.split(";", 1)[0].strip().lower()
                    if content_type not in HTML_CONTENT_TYPES:
                        return None
                    data = bytearray()
                    async for piece in response.content.iter_chunked(1 << 14):
                        data += piece
                        lower = data.lower()
                        if (
                            b"</head>" in lower
                            or b"<body" in lower
                            or len(data) >= MAX_HTML
                        ):
                            break
                    charset = response.charset or "utf-8"
                    try:
                        html_text = bytes(data[:MAX_HTML]).decode(charset, errors="replace")
                    except LookupError:
                        html_text = bytes(data[:MAX_HTML]).decode("utf-8", errors="replace")
                    card = parse(html_text, current)
                    if (
                        card is not None
                        and card.image
                        and skip_homepage_image_domains
                        and host_matches(host, skip_homepage_image_domains)
                        and (
                            is_homepage_url(card.url)
                            or is_homepage_url(url)
                            or is_static_og_image_url(card.image)
                        )
                    ):
                        return Card(
                            url=card.url,
                            title=card.title,
                            description=card.description,
                            site_name=card.site_name,
                            image=None,
                        )
                    return card
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        log.debug("cannot fetch OG metadata for %s: %s", url, exc)
        return None
    return None


async def download_image(
    session: aiohttp.ClientSession | None, url: str, max_bytes: int = MAX_IMAGE
) -> tuple[bytes, str] | None:
    """Download a public OG preview image; returns (bytes, content_type) or None."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "image/jpeg,image/png,image/webp,image/gif,image/*;q=0.8",
    }
    use_pinned = session is None or isinstance(session, aiohttp.ClientSession)
    current = url
    try:
        async with _request_session(session) as client:
            for _ in range(MAX_REDIRECTS + 1):
                if await _validate_url(current, resolve_dns=not use_pinned) is None:
                    log.debug("OG image blocked non-public URL %s", current)
                    return None
                async with client.get(
                    current, headers=headers, timeout=DOWNLOAD_TIMEOUT, allow_redirects=False
                ) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.headers.get("location", "").strip()
                        if not location:
                            return None
                        current = urllib.parse.urljoin(current, location)
                        continue
                    if response.status != 200:
                        log.debug("OG image returned %s for %s", response.status, current)
                        return None
                    raw_type = response.headers.get("content-type", "")
                    content_type = raw_type.split(";", 1)[0].strip().lower()
                    if (
                        not content_type.startswith("image/")
                        or content_type in UNSUPPORTED_IMAGE_TYPES
                    ):
                        log.debug(
                            "OG image %s has unsupported type %s", current, content_type
                        )
                        return None
                    if (response.content_length or 0) > max_bytes:
                        log.debug("OG image %s exceeds %d bytes", current, max_bytes)
                        return None
                    data = bytearray()
                    async for piece in response.content.iter_chunked(1 << 16):
                        data += piece
                        if len(data) > max_bytes:
                            log.debug("OG image %s grew over %d bytes", current, max_bytes)
                            return None
                    if not data:
                        return None
                    return bytes(data), content_type
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        log.debug("cannot download OG image %s: %s", url, exc)
        return None
    return None
