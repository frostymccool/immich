from types import SimpleNamespace

from bridge import house


def cfg(**kw):
    return SimpleNamespace(**{"pages_via_proxy": True, "public_url": "https://bridge.example.test",
                              "trusted_proxies": ["192.0.2.12"], **kw})


def test_only_the_proxy_and_this_machine_get_pages_on_the_plain_port():
    assert house.redirect_to(cfg(), "192.0.2.50", "/upload?share=1") == "https://bridge.example.test/upload?share=1"
    assert house.redirect_to(cfg(), "192.0.2.12", "/") is None
    assert house.redirect_to(cfg(), "127.0.0.1", "/") is None
    assert house.redirect_to(cfg(), "192.0.2.50", "/status") is None
    assert house.redirect_to(cfg(pages_via_proxy=False), "192.0.2.50", "/") is None
    assert house.redirect_to(cfg(trusted_proxies=[]), "192.0.2.50", "/") is None
    assert house.redirect_to(cfg(public_url="http://x"), "192.0.2.50", "/") is None


def test_the_home_header_goes_first_in_the_body_only_when_set():
    page = b"<html><body class=x>\n<h1>hi</h1></body></html>"
    assert house.inject(page, "") == page
    out = house.inject(page, "https://home.example.test/")
    assert out.startswith(b'<html><body class=x>\n<div id="house-bar"><a href="https://home.example.test/"')
    assert b'<script src="/_house/header.js" defer></script>' in out
