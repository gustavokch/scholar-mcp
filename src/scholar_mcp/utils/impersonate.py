"""Retry a refused request as another client: a browser's TLS, or a link previewer.

Borrowed from Belluxx/sharp-search (MIT, ``src/fetch.py``, "Fallbacks"): the
refusal statuses, the bot-check markers and the two link-preview User-Agents.
429 is left out because ``AsyncHttpClient`` treats it as rate limiting, which
no other identity may work around.
"""

import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

import httpx
from curl_cffi.requests import AsyncSession

from scholar_mcp.utils.cf_solver import is_cloudflare_challenge

# 202 and 405 are AWS WAF's challenge and CAPTCHA.
REFUSAL_STATUSES = frozenset({202, 401, 403, 405})

# Anubis and Akamai serve their bot checks with a 200.
BOT_CHECK_MARKERS = (b'id="anubis_version"', b'id="sec-if-cpt-container"')

# curl has already decoded the body; keeping these would make httpx decode it again.
_DROPPED_HEADERS = frozenset({"content-encoding", "content-length", "transfer-encoding"})

# curl counts timeouts in whole milliseconds and reads 0 as no limit at all.
CURL_MIN_TIMEOUT_S = 0.001

# Silverchair hosts (AAP, OUP, JAMA) bounce a cookieless visit through an
# autologin check that appends this to the query, so the page answers the wrong query.
_AUTOLOGIN_MARK = "autologincheck=redirected"


@dataclass(frozen=True)
class Identity:
    name: str
    impersonate: str | None = None  # curl_cffi browser profile (TLS, HTTP/2, headers)
    user_agent: str | None = None  # replaces the profile's User-Agent when set


IDENTITIES = (
    Identity("safari", impersonate="safari"),
    Identity("slackbot", user_agent="Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)"),
    Identity(
        "imessage",
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_11_1) AppleWebKit/601.2.4 "
            "(KHTML, like Gecko) Version/9.0.1 Safari/601.2.4 facebookexternalhit/1.1 "
            "Facebot Twitterbot/1.0"
        ),
    ),
)


def is_refusal(resp: httpx.Response) -> bool:
    """True for a refusal status, a Cloudflare challenge, or a 200 HTML page that is a bot check."""
    if resp.status_code in REFUSAL_STATUSES or is_cloudflare_challenge(resp):
        return True
    if resp.status_code != 200:
        return False
    content_type = resp.headers.get("content-type", "").lower()
    if content_type and "html" not in content_type:
        return False
    return any(marker in resp.content for marker in BOT_CHECK_MARKERS)


async def fetch_as(
    identity: Identity,
    url: str,
    headers: Mapping[str, str] | None,
    timeout: tuple[float, float],
    *,
    before_replay: Callable[[], Awaitable[bool]],
) -> httpx.Response:
    """GET ``url`` as ``identity``, following redirects.

    The User-Agent comes from the identity or its browser profile, never from
    the caller; the caller's other headers are sent as given. ``timeout`` is
    curl's (connect, read) pair, whose sum caps the whole call. A redirect
    that lands on a Silverchair autologin URL is followed by one more request
    for ``url`` in the same session, which now carries the check's cookies,
    unless the landing answered 429 or ``before_replay()``, the caller's
    rate-limit turn for that request, returns False.
    Raises ``curl_cffi.CurlError`` on a transport failure.
    """
    sent = {k: v for k, v in (headers or {}).items() if k.lower() != "user-agent"}
    if identity.user_agent:
        sent["User-Agent"] = identity.user_agent
    started = time.monotonic()

    def left() -> float:
        return sum(timeout) - (time.monotonic() - started)

    async with AsyncSession(impersonate=identity.impersonate) as session:
        r = await session.get(url, headers=sent, timeout=timeout, allow_redirects=True)
        if (
            _AUTOLOGIN_MARK in r.url
            and _AUTOLOGIN_MARK not in url
            and r.status_code != 429
            and left() >= CURL_MIN_TIMEOUT_S
            and await before_replay()
            and (remaining := left()) >= CURL_MIN_TIMEOUT_S
        ):
            connect = min(timeout[0], remaining)
            r = await session.get(
                url, headers=sent, timeout=(connect, remaining - connect), allow_redirects=True
            )
    return httpx.Response(
        r.status_code,
        headers=[(k, v) for k, v in r.headers.multi_items() if k.lower() not in _DROPPED_HEADERS],
        content=r.content,
        request=httpx.Request("GET", r.url),
    )
