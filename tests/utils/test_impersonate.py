import gzip
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import httpx
import pytest

from scholar_mcp.utils.impersonate import IDENTITIES, fetch_as, is_refusal

HTML = "<html><body><h1>Guideline</h1><p>caf\u00e9 au lait</p></body></html>"
TIMEOUT = (2.0, 5.0)


class _Handler(BaseHTTPRequestHandler):
    seen: ClassVar[list[dict[str, str]]] = []

    def do_GET(self):
        type(self).seen.append({k.lower(): v for k, v in self.headers.items()})
        if self.path.startswith("/search"):
            self._silverchair_search()
            return
        if self.path == "/start":
            self.send_response(302)
            self.send_header("Location", "/page")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/page":
            body = gzip.compress(HTML.encode("utf-8"))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Encoding", "gzip")
        else:
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _silverchair_search(self):
        """A cookieless visit bounces through the autologin check onto a mangled query."""
        status = 200
        if "autologincheck" in self.path:
            # ``limited`` makes the check itself answer with a rate limit.
            if "limited" in self.path:
                status = 429
            body = b"results for the mangled query"
        elif "session=1" in self.headers.get("Cookie", ""):
            body = b"real results"
        else:
            self.send_response(302)
            self.send_header("Location", self.path + "?autologincheck=redirected")
            self.send_header("Set-Cookie", "session=1; Path=/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


@pytest.fixture
def server():
    _Handler.seen = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def _identity(name):
    return next(i for i in IDENTITIES if i.name == name)


async def _granted() -> bool:
    return True


async def test_fetch_as_follows_redirect_and_decodes_gzip_once(server):
    resp = await fetch_as(_identity("safari"), f"{server}/start", None, TIMEOUT, before_replay=_granted)

    assert resp.status_code == 200
    assert resp.text == HTML
    assert str(resp.url).endswith("/page")
    assert "content-encoding" not in resp.headers


async def test_fetch_as_user_agent_comes_from_identity_never_caller(server):
    caller = {"User-Agent": "Chrome-X", "Referer": "https://r.example/"}

    await fetch_as(_identity("safari"), f"{server}/echo", caller, TIMEOUT, before_replay=_granted)
    await fetch_as(_identity("slackbot"), f"{server}/echo", caller, TIMEOUT, before_replay=_granted)

    safari, slackbot = _Handler.seen
    assert "Safari" in safari["user-agent"]
    assert "Chrome-X" not in safari["user-agent"]
    assert slackbot["user-agent"] == _identity("slackbot").user_agent
    assert safari["referer"] == slackbot["referer"] == "https://r.example/"


async def test_fetch_as_completes_silverchair_autologin_round_trip(server):
    resp = await fetch_as(
        _identity("safari"), f"{server}/search?q=bronchiolitis", None, TIMEOUT, before_replay=_granted
    )

    assert resp.text == "real results"
    assert str(resp.url) == f"{server}/search?q=bronchiolitis"


async def test_fetch_as_skips_autologin_replay_when_its_turn_is_declined(server):
    async def declined() -> bool:
        return False

    resp = await fetch_as(
        _identity("safari"), f"{server}/search?q=bronchiolitis", None, TIMEOUT, before_replay=declined
    )

    assert resp.text == "results for the mangled query"
    assert len(_Handler.seen) == 2


async def test_fetch_as_leaves_rate_limited_autologin_landing_alone(server):
    asked = []

    async def turn() -> bool:
        asked.append(True)
        return True

    resp = await fetch_as(_identity("safari"), f"{server}/search?limited=1", None, TIMEOUT, before_replay=turn)

    assert resp.status_code == 429
    assert len(_Handler.seen) == 2
    assert asked == []


def _resp(status, body=b"", content_type: str | None = "text/html"):
    headers = {"content-type": content_type} if content_type else {}
    return httpx.Response(status, headers=headers, content=body)


@pytest.mark.parametrize("status", [403, 401, 202, 405])
def test_is_refusal_true_for_refusal_statuses(status):
    assert is_refusal(_resp(status))


@pytest.mark.parametrize("status", [429, 404, 500])
def test_is_refusal_false_for_other_errors(status):
    assert not is_refusal(_resp(status))


def test_is_refusal_true_for_cloudflare_challenge_on_503():
    assert is_refusal(httpx.Response(503, headers={"cf-mitigated": "challenge"}))
    assert not is_refusal(httpx.Response(503))


def test_is_refusal_classifies_bot_check_markers():
    marker = b'<html><div id="anubis_version">1.0</div></html>'

    assert is_refusal(_resp(200, marker))
    assert is_refusal(_resp(200, marker, content_type=None))
    assert not is_refusal(_resp(200, b"%PDF-1.7 " + marker, content_type="application/pdf"))
    assert not is_refusal(_resp(200, b"<html><p>a real page</p></html>"))
