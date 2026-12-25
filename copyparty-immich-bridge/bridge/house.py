"""The bridge's place behind a household sign-in proxy: the shared home header on its pages, and sending people who open a
page on the plain port to the signed-in https address. Both are off unless set (`home_url`, `pages_via_proxy`)."""

from __future__ import annotations

import html
import ipaddress
import re

from bridge.upload_proxy import parse_trusted

PAGE_ROUTES = ("/", "/ui", "/index.html", "/upload", "/upload/")
_BODY = re.compile(rb"<body[^>]*>", re.I)
_ICON = ('<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="#ffd23f" stroke-width="2.4">'
         '<path d="M4 11 12 4l8 7v9H4z"/></svg>')


def inject(page: bytes, home_url: str) -> bytes:
    """`page` with the home button first in <body>. /_house/header.js (the user menu) is served by the proxy itself."""
    if not home_url:
        return page
    bar = (f'\n<div id="house-bar"><a href="{html.escape(home_url)}" title="Home" aria-label="Home">{_ICON}</a></div>\n'
           '<script src="/_house/header.js" defer></script>').encode()
    return _BODY.sub(lambda m: m.group(0) + bar, page, count=1)


def redirect_to(cfg, peer: str, path: str) -> str | None:
    """Where a page request from `peer` belongs instead, or None to serve it here. Only the proxy (and this machine) may
    fetch pages on the plain port; machine callers keep using it with their own token."""
    if not cfg.pages_via_proxy or not cfg.public_url.startswith("https://") or path.split("?")[0] not in PAGE_ROUTES:
        return None
    trusted = parse_trusted(cfg.trusted_proxies)
    if not trusted:  # without knowing the proxy, redirecting would send its own requests round in a loop
        return None
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return None
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.is_loopback or any(ip in net for net in trusted):
        return None
    return cfg.public_url + path
