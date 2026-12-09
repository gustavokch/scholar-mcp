import asyncio
import email.utils
import logging
import math
import random
import re
import socket
import ssl
import threading
import time
import urllib.parse
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar, Literal

import httpx
from curl_cffi import CurlError

from scholar_mcp.config import Settings
from scholar_mcp.utils.cf_solver import (
    CLEARANCE_IMPERSONATE,
    SOLVE_MAX_WAIT_S,
    SOLVE_MIN_BUDGET_S,
    CloudflareSolver,
    is_cloudflare_challenge,
)
from scholar_mcp.utils.ctxstate import ContextScoped
from scholar_mcp.utils.impersonate import (
    CURL_MIN_TIMEOUT_S,
    IDENTITIES,
    Identity,
    fetch_as,
    is_refusal,
)
from scholar_mcp.utils.rate_limit import AsyncRateLimiter

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

DEFAULT_HOST_RATES: dict[str, float] = {
    "arxiv.org": 0.33,
    "api.fda.gov": 4.0,
    "api.crossref.org": 10.0,
    "api.openalex.org": 10.0,
    "www.ebi.ac.uk": 10.0,
    "clinicaltrials.gov": 5.0,
    "rxnav.nlm.nih.gov": 5.0,
    "pesquisa.bvsalud.org": 1.0,
}
DEFAULT_FALLBACK_RATE = 5.0

# Hosts whose 403 is a bot shield reacting to bursts, not a real "forbidden".
# pesquisa.bvsalud.org rejected ~30 requests during an eval run even under the
# configured rate; for these hosts a 403 must back the whole host bucket off
# and retry, like a 429. Elsewhere a 403 stays fatal.
BOT_SHIELD_403_HOSTS = frozenset({"pesquisa.bvsalud.org"})

# A 403 whose body is a Bunny shield/challenge page cannot be cleared by a
# plain HTTP retry -- it wants a real browser. Retrying only burns the stage
# budget and throttles the shared host bucket for every concurrent coroutine.
# Bunny-specific only: generic challenge phrases ("just a moment", "captcha",
# ...) stay in UNEXPECTED_HTML_MARKERS and must retry with backoff, since a
# mere mention of them is not proof of an impassable shield.
BOT_SHIELD_HTML_MARKER_GROUPS = (
    ("shield-templates-prod",),
    ("b-cdn.net", "block.html"),
)

UNEXPECTED_HTML_MARKERS = (
    "cloudflare",
    "ddg",
    "challenge-platform",
    "just a moment",
    "captcha",
    "attention required",
)


def _html_sample(resp: httpx.Response, max_chars: int = 1000) -> str | None:
    """Return a lowercased HTML body sample, or None if affirmatively non-HTML.

    Only a present, affirmatively non-HTML content-type rejects the match
    (e.g. ``application/json``); a missing or empty content-type falls
    through to body sniffing so a CDN that omits the header cannot silently
    revert to retry-burn. Decoding is bounded: bytes are sliced before
    decoding so a multi-megabyte body is never decoded in full.
    """
    content_type = resp.headers.get("content-type", "").lower()
    if content_type and "text/html" not in content_type:
        return None
    charset = resp.charset_encoding or "utf-8"
    return resp.content[: max_chars * 4].decode(charset, errors="replace").lower()


def _matches_html_markers(
    resp: httpx.Response,
    markers: Sequence[str],
    max_chars: int = 1000,
) -> bool:
    """Return True if resp looks like HTML and matches any marker."""
    sample = _html_sample(resp, max_chars)
    if sample is None:
        return False
    return any(marker.lower() in sample for marker in markers)


def _matches_html_marker_groups(
    resp: httpx.Response,
    groups: Sequence[Sequence[str]],
    max_chars: int = 1000,
) -> bool:
    """Return True if resp matches any conjunctive marker group."""
    sample = _html_sample(resp, max_chars)
    if sample is None:
        return False
    return any(all(m in sample for m in group) for group in groups)

# Longest server-supplied Retry-After that ``get`` sleeps through and retries.
# A longer one means no retry inside this call can succeed (OpenAlex answers
# 660 s once its free daily budget is spent), so ``get`` fails fast and the
# host is short-circuited instead -- sleeping a clamped 60 s per attempt only
# turned one optional enrichment call into a three-minute stall.
MAX_RETRY_AFTER = 60.0

# Ceiling on how long a long Retry-After short-circuits its host. A hostile or
# misconfigured value must not blackhole a host for hours; past this the host
# is re-probed with one request.
MAX_RATE_LIMITED_HOST_S = 1800.0

# How long a "permanently dead" host verdict (DNS failure, bad cert) is
# trusted before the next request re-probes the host. Long enough that a
# stage chain does not eat the retry cost mid-run, short enough that a fixed
# mirror recovers within one server uptime window instead of needing a
# restart.
DEAD_HOST_TTL_S = 1800.0


@dataclass(frozen=True)
class FetchFailure:
    """Typed record of why ``AsyncHttpClient.get`` returned ``None``.

    ``kind`` discriminates the terminal failure: an HTTP status (``"http"``),
    a transport/timeout error after retries (``"transport"``), or any other
    unexpected exception (``"exception"``). ``status`` carries the HTTP status
    for ``"http"`` failures only; ``detail`` is the reason phrase or the
    exception class name. Consumers map this to vocabulary like
    "blocked"/"failed" instead of sniffing free-form strings.
    """

    kind: Literal["transport", "http", "exception"]
    status: int | None
    detail: str


def _host_key(host: str | None) -> str:
    """Group a bare hostname into its rate-limiting bucket.

    Takes a hostname with no port and no userinfo -- use ``_limiter_for_url`` to
    get one out of a URL. Splitting a port off here would corrupt a bare IPv6
    literal, and splitting userinfo off would key the bucket on the username.
    A Unicode hostname is keyed on its punycode spelling, the one httpx sends,
    so a host reached under either spelling shares one bucket.
    """
    hostname = (host or "").lower().strip()
    if not hostname.isascii():
        try:
            hostname = httpx.URL(scheme="http", host=hostname).raw_host.decode("ascii")
        except httpx.InvalidURL:
            pass
    if hostname == "ncbi.nlm.nih.gov" or hostname.endswith(".ncbi.nlm.nih.gov"):
        return "ncbi.nlm.nih.gov"
    if hostname == "arxiv.org" or hostname.endswith(".arxiv.org"):
        return "arxiv.org"
    if hostname == "pesquisa.bvsalud.org" or hostname.endswith(".bvsalud.org"):
        return "pesquisa.bvsalud.org"
    return hostname


class _HopHeld(Exception):
    """A redirect pointed at a host that is paused, so the hop was not sent.

    ``status`` is the status that short-circuited the host, or None when a
    throttle on it would outlast the call's deadline.
    """

    def __init__(self, host_key: str, status: int | None) -> None:
        super().__init__(host_key)
        self.host_key = host_key
        self.status = status


_PERMANENT_TRANSPORT_EXCEPTIONS = (
    socket.gaierror,
    ssl.SSLCertVerificationError,
)


def _limiter_spacing(limiter: AsyncRateLimiter) -> float:
    """Lower bound on what this limiter's next ``acquire`` will cost.

    A retry does not begin at the end of its backoff: it begins when the bucket
    lets it through. ``_reserve`` consumes a token, so the exact figure cannot
    be peeked -- but one token interval, or whatever is left of an installed
    throttle, is knowable from plain reads and is the part a deadline gate
    would otherwise be blind to. Under-costing it puts the park inside the
    caller's ceiling, where the cancellation lands mid-``acquire`` and the
    status the ladder was holding is lost.
    """
    interval = 1.0 / limiter.rate_per_sec if limiter.rate_per_sec > 0 else 0.0
    return max(interval, limiter.throttled_until - time.monotonic())


def _is_permanent_transport_error(exc: BaseException) -> bool:
    """True when exc or any chained cause/context is a permanent network failure.

    socket.gaierror (DNS lookup failure) and ssl.SSLCertVerificationError (untrusted
    or self-signed certificate) do not clear on retry with backoff.

    The chain walk keeps a visited set: ``__context__`` can link exceptions in a
    cycle (respx wraps handler exceptions that way), which would hang the walk.
    """
    seen: set[int] = set()
    curr: BaseException | None = exc
    while curr is not None and id(curr) not in seen:
        seen.add(id(curr))
        if isinstance(curr, _PERMANENT_TRANSPORT_EXCEPTIONS):
            return True
        curr = curr.__cause__ or curr.__context__
    return False


def _parse_retry_after(resp: httpx.Response) -> float | None:
    """Extract Retry-After header value as a non-negative duration in seconds.

    Uncapped: ``get`` compares it against ``MAX_RETRY_AFTER`` to choose between
    retrying and short-circuiting the host.
    """
    raw = resp.headers.get("Retry-After")
    if not raw:
        return None
    raw = raw.strip()
    try:
        seconds = float(raw)
    except ValueError:
        pass
    else:
        # float() also accepts "inf"/"nan"; neither is a usable duration.
        if not math.isfinite(seconds):
            return None
        return max(0.0, seconds)
    try:
        dt = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    delta = (dt - datetime.now(UTC)).total_seconds()
    return max(0.0, delta)


def _asks_to_wait(resp: httpx.Response) -> bool:
    """A 429, or a retryable status with Retry-After: the host told every client to pause."""
    if resp.status_code == 429:
        return True
    return resp.status_code in RETRYABLE_STATUS_CODES and _parse_retry_after(resp) is not None


# Request headers that stay with the host they were meant for: curl and httpx
# both drop them when a redirect changes host.
_HOST_BOUND_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


def _headers_after_redirect(
    requested_url: str, landed_url: str, headers: dict[str, str] | None
) -> dict[str, str] | None:
    """The caller's ``headers`` for a request sent straight to ``landed_url``, where ``requested_url`` led."""
    if not headers or httpx.URL(landed_url).raw_host == httpx.URL(requested_url).raw_host:
        return headers
    return {k: v for k, v in headers.items() if k.lower() not in _HOST_BOUND_HEADERS}

# How much of a failing response body to quote in the log. Bytes are sliced before
# decoding so a multi-megabyte PDF or XML body is never decoded in full.
ERROR_BODY_LOG_CHARS = 500

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")


def _sanitize_error_body(content: bytes, content_type: str = "") -> str:
    """Format and sanitize an HTTP error response body for logging."""
    if not content:
        return ""
    sample = content[: ERROR_BODY_LOG_CHARS * 2].decode("utf-8", "replace")
    is_html = (
        "text/html" in (content_type or "").lower()
        or "<html" in sample.lower()
        or "<!doctype" in sample.lower()
    )
    if is_html:
        cleaned = _HTML_COMMENT_RE.sub(" ", sample)
        cleaned = _HTML_SCRIPT_STYLE_RE.sub(" ", cleaned)
        cleaned = _HTML_TAG_RE.sub(" ", cleaned)
        cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
        return cleaned[:ERROR_BODY_LOG_CHARS]
    cleaned = _WHITESPACE_RE.sub(" ", sample).strip()
    return cleaned[:ERROR_BODY_LOG_CHARS]

def _log_expected_status(log_url: str, resp: httpx.Response) -> None:
    """Record an error status the caller declared expected.

    A registry answering 404 for a DOI it does not hold is routine, but so is a
    404 caused by broken URL quoting or a wrong base path. Dropping the record
    entirely makes the two indistinguishable, so the miss is kept at DEBUG.
    """
    logger.debug(
        "HTTP GET %s returned expected status %d: %s",
        log_url,
        resp.status_code,
        _sanitize_error_body(resp.content, resp.headers.get("content-type", "")),
    )

# Query parameters whose values must never reach the log stream. Kept narrow:
# only credential-bearing keys. `email` is here because NCBI's contact
# address identifies the operator, not because it is a key.
SENSITIVE_QUERY_PARAMS = frozenset(
    {"api_key", "apikey", "email", "token", "access_token"}
)


def redact_url(url: str) -> str:
    """Return ``url`` with the values of sensitive query parameters masked."""
    parsed = urllib.parse.urlparse(url)
    if not parsed.query:
        return url
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    if not any(key.lower() in SENSITIVE_QUERY_PARAMS for key, _ in pairs):
        return url
    masked = [
        (key, "REDACTED" if key.lower() in SENSITIVE_QUERY_PARAMS else value)
        for key, value in pairs
    ]
    return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(masked)))


class FetchError(RuntimeError):
    """Raised by callers when AsyncHttpClient returns None for a request.

    `AsyncHttpClient.get` reports failure by returning None, so a caller that
    ignores it only discovers the miss when the response is dereferenced. Client
    code raises this instead, so the failure is explicit and can be logged and
    flagged as `CacheMetadata.error`.
    """


class AsyncHttpClient:
    """Shared HTTP client with rate-limiting, retries, and NCBI credential injection."""

    # Process-global limiter registry, bounded by the number of distinct hosts.
    # A second client built from the same settings (the resolver's fallback
    # path) must not double the effective rate against a host, and a caller
    # that builds a client per request in its own asyncio.run (zimqa) must
    # still share the process-wide budget rather than mint a fresh bucket per
    # call. Both shapes need one map keyed by host.
    #
    # The limiter carries no loop-bound state (its lock is a threading.Lock
    # held across arithmetic only), so loops, threads, and client instances
    # can all share one bucket safely.
    #
    # Keyed and unkeyed NCBI callers share one bucket at the most conservative
    # rate seen for the host: NCBI counts requests per IP, not per client or
    # per key, so two buckets would put the sum of both rates against one
    # ceiling. Flooring the rate loses throughput only in a process mixing
    # credentials, which is not a deployment shape we ship.
    _limiters: dict[str, AsyncRateLimiter] = {}
    _limiters_lock = threading.Lock()

    # Cache of hosts with permanent transport failures (DNS resolution or SSL
    # certificate verification errors). Subsequent requests to these hosts
    # short-circuit immediately without making network calls. Keyed on host,
    # valued on the monotonic deadline the verdict expires -- a DNS blip or a
    # cert renewal window must not blackhole a host for the rest of the
    # process's life, so the verdict is re-probed after DEAD_HOST_TTL_S.
    _dead_hosts: ClassVar[dict[str, float]] = {}
    _dead_hosts_lock = threading.Lock()

    # Hosts that answered with a Retry-After beyond MAX_RETRY_AFTER, valued on
    # (monotonic deadline, status). Requests short-circuit until the deadline
    # rather than parking on the limiter: the caller gets its miss now and can
    # fall back, instead of sleeping through a window no retry can outlast.
    _rate_limited_hosts: ClassVar[dict[str, tuple[float, int]]] = {}
    _rate_limited_hosts_lock = threading.Lock()

    # Typed record of the most recent terminal failure, per requesting task.
    # ContextScoped: the client is a shared singleton, so a plain attribute
    # would leak one request's failure into every concurrent call.
    last_failure: ContextScoped[FetchFailure | None] = ContextScoped(lambda: None)

    def __init__(
        self,
        settings: Settings | None = None,
        max_retries: int = 4,
        backoff_base: float = 0.5,
        min_429_wait: float = 1.0,
    ) -> None:
        self.settings = settings or Settings.load()
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        # Floor on the pause after a 429, or after a bot-shield 403 (BVS).
        # NCBI counts requests in a 1.0s sliding window, so anything shorter
        # can retry inside the window that rejected us. Tests set it to 0.0
        # to keep the suite fast.
        self.min_429_wait = min_429_wait
        self.client = httpx.AsyncClient(
            # Per-phase, not scalar: a scalar bounds connect at the full
            # request budget, so one hopeless connect consumes the whole
            # ceiling. Read/write/pool legitimately need request_timeout;
            # connect gets its own (small) bound, client-wide.
            timeout=httpx.Timeout(
                connect=float(self.settings.connect_timeout_s),
                read=float(self.settings.request_timeout),
                write=float(self.settings.request_timeout),
                pool=float(self.settings.request_timeout),
            ),
            follow_redirects=True,
            headers={
                "User-Agent": f"ScholarMCP/1.0.0 (mailto:{self.settings.pubmed_email or 'scholar-mcp@example.com'})"
            },
        )
        self.cf_solver: CloudflareSolver | None = (
            CloudflareSolver(self.settings.cf_solver_path) if self.settings.cf_solver_path else None
        )
        # One solve per host at a time (see _attempt_with_clearance); one lock
        # per host that ever served a challenge.
        self._solve_locks: dict[str, asyncio.Lock] = {}

    def _limiter_for_url(self, url: str) -> AsyncRateLimiter:
        """Limiter for ``url``'s host, with the port and any userinfo stripped."""
        parsed = urllib.parse.urlparse(url)
        return self._limiter_for(parsed.hostname or parsed.netloc)

    def _limiter_for(self, host: str) -> AsyncRateLimiter:
        host_key = _host_key(host)
        if host_key == "ncbi.nlm.nih.gov":
            rate = self.settings.ncbi_rate_limit
        elif host_key == "api.semanticscholar.org":
            # S2 shared pool without a key; dedicated quota with one.
            rate = 5.0 if self.settings.s2_api_key else 1.0
        elif host_key in DEFAULT_HOST_RATES:
            rate = DEFAULT_HOST_RATES[host_key]
        else:
            rate = DEFAULT_FALLBACK_RATE
        with self._limiters_lock:
            limiter = self._limiters.get(host_key)
            if limiter is None:
                limiter = AsyncRateLimiter(rate_per_sec=rate)
                self._limiters[host_key] = limiter
            elif limiter.rate_per_sec > rate:
                limiter.rate_per_sec = rate
            return limiter

    @classmethod
    def limiter_bucket_count(cls) -> int:
        """Total live limiters. For tests and diagnostics."""
        with cls._limiters_lock:
            return len(cls._limiters)

    @classmethod
    def reset_limiters(cls) -> None:
        """Drop every limiter bucket, dead host, and rate-limited host. For tests; never call it on a live server."""
        with cls._limiters_lock:
            cls._limiters.clear()
        with cls._dead_hosts_lock:
            cls._dead_hosts.clear()
        with cls._rate_limited_hosts_lock:
            cls._rate_limited_hosts.clear()

    @classmethod
    def reset_dead_hosts(cls) -> None:
        """Drop every dead-host verdict. For tests; never call it on a live server."""
        with cls._dead_hosts_lock:
            cls._dead_hosts.clear()

    @classmethod
    def is_dead_host(cls, host: str) -> bool:
        """True when host suffered a permanent transport failure within DEAD_HOST_TTL_S."""
        key = _host_key(host)
        with cls._dead_hosts_lock:
            deadline = cls._dead_hosts.get(key)
            if deadline is None:
                return False
            if deadline <= time.monotonic():
                del cls._dead_hosts[key]
                return False
            return True

    @classmethod
    def mark_dead_host(cls, host: str) -> None:
        """Record host as dead until DEAD_HOST_TTL_S from now."""
        with cls._dead_hosts_lock:
            cls._dead_hosts[_host_key(host)] = time.monotonic() + DEAD_HOST_TTL_S

    @classmethod
    def _rate_limited_status(cls, host_key: str) -> int | None:
        """Status that rate-limited ``host_key``, or None once the window has passed."""
        with cls._rate_limited_hosts_lock:
            entry = cls._rate_limited_hosts.get(host_key)
            if entry is None:
                return None
            if entry[0] <= time.monotonic():
                del cls._rate_limited_hosts[host_key]
                return None
            return entry[1]

    @classmethod
    def _mark_rate_limited(cls, host_key: str, retry_after: float, status: int) -> None:
        deadline = time.monotonic() + min(retry_after, MAX_RATE_LIMITED_HOST_S)
        with cls._rate_limited_hosts_lock:
            cls._rate_limited_hosts[host_key] = (deadline, status)

    def is_throttled(self, host: str) -> bool:
        """True when ``host`` is parked or short-circuited by a server rate limit.

        Covers both a limiter throttle deadline in the future (Retry-After within
        MAX_RETRY_AFTER, or a 429/shielded 403 backoff) and a host short-circuited
        by a Retry-After beyond it. Read-only: an unknown host is not throttled
        and gets no bucket.
        """
        key = _host_key(host)
        with self._limiters_lock:
            limiter = self._limiters.get(key)
        if limiter is not None and limiter.throttled_until > time.monotonic():
            return True
        return self._rate_limited_status(key) is not None

    def _merge_params(self, url: str, params: dict[str, Any] | None) -> str:
        """Fold ``params`` into the URL query.

        httpx replaces the whole query string when ``params`` is passed to
        ``client.get``, which would discard anything ``_inject_credentials`` adds.
        Merging first, then handing httpx a single URL, keeps both.
        """
        if not params:
            return url
        parsed = urllib.parse.urlparse(url)
        query_dict = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        for key, value in params.items():
            if value is None:
                # Match httpx, which drops None-valued params from the wire.
                continue
            if isinstance(value, (list, tuple)):
                query_dict[key] = [str(item) for item in value]
            else:
                query_dict[key] = [str(value)]
        new_query = urllib.parse.urlencode(query_dict, doseq=True)
        return urllib.parse.urlunparse(parsed._replace(query=new_query))

    @staticmethod
    def _takes_eutils_params(parsed: urllib.parse.ParseResult) -> bool:
        """Whether ``parsed`` names an endpoint that reads api_key/email/tool.

        Only E-utilities and the PMC ID converter accept these. Every other
        NCBI host serves ordinary pages and files that ignore them -- and the
        resolver hands this client whatever OA location Unpaywall reports,
        which for PMC is routinely ``www.ncbi.nlm.nih.gov/pmc/articles/...``.
        Matching the whole domain would append the API key to those downloads
        for no benefit, so the match stays on the endpoints that use it.
        """
        hostname = (parsed.hostname or "").lower()
        if hostname == "eutils.ncbi.nlm.nih.gov":
            return True
        is_ncbi = hostname == "ncbi.nlm.nih.gov" or hostname.endswith(".ncbi.nlm.nih.gov")
        return is_ncbi and "/pmc/utils/idconv/" in parsed.path

    def _inject_credentials(self, url: str) -> str:
        parsed = urllib.parse.urlparse(url)
        if self._takes_eutils_params(parsed):
            query_dict = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            if self.settings.pubmed_api_key and "api_key" not in query_dict:
                query_dict["api_key"] = [self.settings.pubmed_api_key]
            if self.settings.pubmed_email and "email" not in query_dict:
                query_dict["email"] = [self.settings.pubmed_email]
            if self.settings.pubmed_tool and "tool" not in query_dict:
                query_dict["tool"] = [self.settings.pubmed_tool]
            new_query = urllib.parse.urlencode(query_dict, doseq=True)
            return urllib.parse.urlunparse(parsed._replace(query=new_query))
        return url

    def is_unexpected_html(self, resp: httpx.Response) -> bool:
        return _matches_html_markers(resp, UNEXPECTED_HTML_MARKERS)

    def is_challenge_html(self, resp: httpx.Response) -> bool:
        return _matches_html_marker_groups(resp, BOT_SHIELD_HTML_MARKER_GROUPS)

    _is_challenge_html = is_challenge_html  # mirrors _is_unexpected_html at :466

    _is_unexpected_html = is_unexpected_html

    async def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        ok_statuses: frozenset[int] | set[int] | None = None,
        quiet_statuses: frozenset[int] | set[int] | None = None,
        retryable_statuses: frozenset[int] | set[int] | None = None,
        deadline: float | None = None,
        request_timeout: float | None = None,
        bot_fallback: bool = False,
    ) -> httpx.Response | None:
        """GET with rate-limiting and retries.

        Non-retryable failures report as ``None``.

        ``deadline`` is an absolute ``time.monotonic()`` value bounding the
        whole ladder, not one attempt. It makes the retry loop budget-aware:
        a retry is declined once the backoff plus another attempt -- costed
        from the previous one -- would land past the deadline, the in-flight
        attempt is clamped to ``min(request_timeout, time left)``, and a rate
        limiter turn that would start at or past the deadline is declined
        before a request is issued. The point is that the ladder ends itself
        while the terminal failure still carries the status the host answered
        with -- a caller's outer ``asyncio.wait_for`` firing mid-attempt
        replaces that status with a bare cancellation. ``None`` (the default)
        leaves the loop exactly as it was for every caller that does not opt in.

        Redirects are followed one hop at a time. A hop to another host waits
        out a throttle on that host, and is not sent while that host is
        short-circuited: the pause a 429 installs holds for requests that
        reach the host through a redirect, too.

        ``request_timeout`` replaces ``settings.request_timeout`` as the
        per-attempt read/write/pool ceiling for this call only (the connect
        bound is unchanged). Absent, every caller keeps the client-wide value.

        ``ok_statuses`` lists statuses the caller must inspect itself, so they are
        returned as-is instead (e.g. api.fda.gov uses 404 for "no matches found",
        a valid answer rather than a fetch failure).

        ``quiet_statuses`` lists statuses that are an expected miss rather than a
        defect, so they report as ``None`` like any other failure but without the
        warning (e.g. a scholarly registry answering 404 for a DOI it does not
        hold). Callers needing the response object want ``ok_statuses`` instead.

        ``retryable_statuses`` narrows the default ``RETRYABLE_STATUS_CODES``
        for this call, but does not disable the two host-specific retry
        bypasses: a bot-shield 403 and the NCBI external-viewer timeout 400
        are retried even when the override excludes them.

        A status in any of these sets is still logged at DEBUG when it is
        ``>= 400``, so a 404 caused by a bad URL or a misconfigured parameter
        stays recoverable at ``LOG_LEVEL=DEBUG`` rather than vanishing.

        The three status kwargs are deliberately independent and are not
        merged into a single status-policy object; call sites pass them by
        keyword, and that convention is not enforced with a ``*`` marker.

        ``bot_fallback`` retries a refusal the ladder ends with (its last
        response passes ``is_refusal``, even when the status rules above turned
        it into ``None``) as each identity in ``utils.impersonate``, within the
        same ``deadline``. A Cloudflare challenge ends the ladder at once,
        since no plain retry can pass one. The first answer that is not a
        refusal goes through the status rules above; when every identity is
        refused, the ladder's own outcome stands. A 429 never starts it. An
        identity's 429, or its retryable status with Retry-After, ends it and
        backs off the host that sent it, as the ladder would. It runs only
        when the caller opts in and ``settings.enable_http_impersonation`` is
        set.
        """
        fallback = bot_fallback and self.settings.enable_http_impersonation
        resp, last = await self._get_with_retries(
            url,
            headers=headers,
            params=params,
            ok_statuses=ok_statuses,
            quiet_statuses=quiet_statuses,
            retryable_statuses=retryable_statuses,
            deadline=deadline,
            request_timeout=request_timeout,
            challenge_ends=fallback,
        )
        if not fallback:
            return resp
        if last is None or not is_refusal(last):
            return resp
        return await self._refusal_fallback(
            self._inject_credentials(self._merge_params(url, params)),
            headers,
            resp,
            ok_statuses=ok_statuses,
            quiet_statuses=quiet_statuses,
            deadline=deadline,
            request_timeout=request_timeout,
        )

    async def _get_with_retries(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        ok_statuses: frozenset[int] | set[int] | None = None,
        quiet_statuses: frozenset[int] | set[int] | None = None,
        retryable_statuses: frozenset[int] | set[int] | None = None,
        deadline: float | None = None,
        request_timeout: float | None = None,
        challenge_ends: bool = False,
    ) -> tuple[httpx.Response | None, httpx.Response | None]:
        """The httpx retry ladder behind ``get``; see its docstring.

        Returns ``get``'s result and the response ``last_failure`` describes
        (the one returned, if any), so a refusal the status rules turned into
        ``None`` stays inspectable; the second is None when the ladder ended
        without a response. ``challenge_ends`` makes a Cloudflare challenge
        final rather than retryable, for a caller with a fallback that can
        pass it.
        """
        # Per-attempt read/write/pool ceiling. ``request_timeout`` replaces the
        # client-wide setting for this call only, for a host whose healthy
        # responses outlast it (BVS holds a connection 37-43 s when degraded,
        # against the 30 s default every other provider keeps).
        attempt_timeout = float(
            self.settings.request_timeout if request_timeout is None else request_timeout
        )
        target_url = self._inject_credentials(self._merge_params(url, params))
        log_url = redact_url(target_url)
        limiter = self._limiter_for_url(target_url)
        host_key = _host_key(urllib.parse.urlparse(target_url).hostname)
        effective_retry_statuses = retryable_statuses if retryable_statuses is not None else RETRYABLE_STATUS_CODES

        if self.is_dead_host(host_key):
            self.last_failure = FetchFailure("transport", None, "DeadHostCached")
            logger.info("HTTP GET %s skipped: host %s is marked permanently dead", log_url, host_key)
            return None, None

        rate_limited_status = self._rate_limited_status(host_key)
        if rate_limited_status is not None:
            self.last_failure = FetchFailure("http", rate_limited_status, "RateLimitedCached")
            logger.info("HTTP GET %s skipped: host %s is rate-limited", log_url, host_key)
            return None, None

        # Cost of the last attempt, used to decide whether the next one fits the
        # deadline. A budget that fits the backoff but not the request starts an
        # attempt that gets cut off, and the completed response already in hand
        # is lost with it. Measured rather than guessed: a host in a degraded
        # window fails at a consistent speed, so the previous attempt is the
        # best available predictor of the next.
        last_attempt_cost = 0.0
        # Whether *this* call has already written ``last_failure``. The
        # attribute itself cannot answer that: it is cleared only on success,
        # and its ContextScoped dict is shared with child tasks, so a stale
        # FetchFailure outlives the call that made it. The bailout below needs
        # the intra-call answer -- keep the 503 from the attempt before the
        # limiter declined a turn past the deadline -- without inheriting an
        # earlier call's status for a call that opened no socket.
        recorded_failure = False
        last_resp: httpx.Response | None = None

        for attempt in range(self.max_retries):
            got_turn = await limiter.acquire_before(math.inf if deadline is None else deadline)
            timeout: httpx.Timeout | None = None
            if deadline is not None:
                # Recomputed after the turn, not before: the limiter can park
                # the call on its own (1 req/s buckets, plus the throttle a 429
                # or a shielded 403 installs), and declines a turn that would
                # start past the deadline.
                remaining = deadline - time.monotonic()
                if not got_turn or remaining <= 0:
                    if not recorded_failure:
                        self.last_failure = FetchFailure(
                            "transport", None, "DeadlineExceeded"
                        )
                    logger.info(
                        "HTTP GET %s stopped before attempt %d/%d: budget exhausted",
                        log_url,
                        attempt + 1,
                        self.max_retries,
                    )
                    return None, last_resp
                timeout = self._deadline_timeout(attempt_timeout, remaining)
            elif request_timeout is not None:
                timeout = httpx.Timeout(
                    connect=float(self.settings.connect_timeout_s),
                    read=attempt_timeout,
                    write=attempt_timeout,
                    pool=attempt_timeout,
                )
            # Outside the ``try``: the ``except`` below reads it to cost the
            # attempt, and a statement inserted above it inside the block would
            # turn a transport error into an UnboundLocalError.
            attempt_started = time.monotonic()
            try:
                resp = await self._send_following(
                    target_url, headers, timeout, host_key, deadline, attempt_timeout
                )
                last_attempt_cost = time.monotonic() - attempt_started
                last_resp = resp
                # Every verdict below belongs to the host that sent the
                # response, which a redirect may have moved off the requested one.
                answered = _host_key(resp.url.host)
                # A bot-shield 403 normally behaves like a 429: throttle the whole
                # host bucket and retry. The exception is a 403 carrying a JS
                # challenge page, which no number of plain HTTP retries can pass.
                # A 403 from any other host stays fatal.
                is_shield_host_403 = (
                    resp.status_code == 403 and answered in BOT_SHIELD_403_HOSTS
                )
                is_challenge_html = (
                    is_shield_host_403 and self._is_challenge_html(resp)
                )
                shielded_403 = is_shield_host_403 and not is_challenge_html
                # NCBI E-utilities reports an internal viewer timeout as HTTP 400:
                # 'Error: External viewer error: Empty Response. Bytes read: 0 Status: Timeout'
                # Only the timeout variant is transient -- a viewer error without it
                # is a permanent request defect and must stay fatal on the first try.
                ncbi_viewer_timeout = (
                    resp.status_code == 400
                    and answered == "ncbi.nlm.nih.gov"
                    and b"External viewer error" in resp.content
                    and b"Status: Timeout" in resp.content
                )
                is_retryable = (
                    resp.status_code in effective_retry_statuses
                    or shielded_403
                    or ncbi_viewer_timeout
                )
                retry_after = _parse_retry_after(resp) if is_retryable else None
                # A Cloudflare challenge answers every plain retry the same way;
                # a caller whose fallback can pass one gets it at once.
                final_challenge = (
                    challenge_ends and is_retryable and is_cloudflare_challenge(resp)
                )
                if retry_after is not None and retry_after > MAX_RETRY_AFTER:
                    # Falls through to the terminal path, which reports the
                    # real status. Not a limiter throttle: that would park
                    # every sibling caller instead of letting it fail over.
                    self._mark_rate_limited(answered, retry_after, resp.status_code)
                    logger.info(
                        "HTTP GET %s returned status %d with Retry-After %.0fs; "
                        "not retrying, host short-circuited",
                        log_url,
                        resp.status_code,
                        retry_after,
                    )
                elif is_retryable and attempt < self.max_retries - 1 and not final_challenge:
                    calc_wait = self.backoff_base * (2**attempt) + random.uniform(
                        0, 0.1 * self.backoff_base
                    )
                    # Throttled before the deadline gate below, on purpose. The
                    # bucket is shared by every coroutine on this host and the
                    # server asked all of them to back off; this caller giving
                    # up on its own budget is no reason to let the siblings keep
                    # hammering. The gate counts ``wait_time`` itself, so the
                    # refusal is correct whichever host the throttle lands on.
                    if resp.status_code == 429 or shielded_403:
                        wait_time = max(
                            retry_after or 0.0, calc_wait, self.min_429_wait
                        )
                        self._limiter_for(answered).throttle(wait_time)
                    else:
                        wait_time = max(retry_after or 0.0, calc_wait)
                        if retry_after is not None:
                            self._limiter_for(answered).throttle(wait_time)

                    self.last_failure = FetchFailure(
                        "http", resp.status_code, resp.reason_phrase or ""
                    )
                    recorded_failure = True

                    if (
                        deadline is not None
                        and time.monotonic()
                        + wait_time
                        + _limiter_spacing(limiter)
                        + last_attempt_cost
                        >= deadline
                    ):
                        # Falling through, not sleeping: the terminal path below
                        # reports this response with its real status, which is
                        # what a caller classifying the failure needs. Retrying
                        # here would only be cancelled by the caller's own
                        # ceiling, and the status would be lost with it.
                        logger.info(
                            "HTTP GET %s stopped after attempt %d/%d on status %d: "
                            "budget cannot fit another attempt",
                            log_url,
                            attempt + 1,
                            self.max_retries,
                            resp.status_code,
                        )
                    else:
                        # Routine on rate-limited hosts; only terminal failure is a warning.
                        logger.info(
                            "HTTP GET %s returned retryable status %d (attempt %d/%d), retrying in %.2fs",
                            log_url,
                            resp.status_code,
                            attempt + 1,
                            self.max_retries,
                            wait_time,
                        )
                        await asyncio.sleep(wait_time)
                        continue
                return self._settle(resp, log_url, ok_statuses, quiet_statuses), resp
            except _HopHeld as held:
                # Nothing reached the paused host, and no fallback may: its
                # identities would follow the same redirect.
                if held.status is not None:
                    self.last_failure = FetchFailure("http", held.status, "RateLimitedCached")
                    reason = "is rate-limited"
                else:
                    if not recorded_failure:
                        self.last_failure = FetchFailure("transport", None, "DeadlineExceeded")
                    reason = "is throttled past the budget"
                logger.info(
                    "HTTP GET %s stopped on attempt %d/%d: it redirects to %s, which %s",
                    log_url,
                    attempt + 1,
                    self.max_retries,
                    held.host_key,
                    reason,
                )
                return None, None
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_attempt_cost = time.monotonic() - attempt_started
                if _is_permanent_transport_error(exc):
                    self.mark_dead_host(host_key)
                    self.last_failure = FetchFailure("transport", None, type(exc).__name__)
                    logger.warning(
                        "HTTP GET %s failed permanently on attempt %d: %s",
                        log_url,
                        attempt + 1,
                        exc,
                    )
                    return None, None
                if attempt < self.max_retries - 1:
                    wait_time = self.backoff_base * (2**attempt) + random.uniform(
                        0, 0.1 * self.backoff_base
                    )
                    if (
                        deadline is None
                        or time.monotonic()
                        + wait_time
                        + _limiter_spacing(limiter)
                        + last_attempt_cost
                        < deadline
                    ):
                        logger.info(
                            "HTTP GET %s raised %s (attempt %d/%d), retrying in %.2fs: %s",
                            log_url,
                            type(exc).__name__,
                            attempt + 1,
                            self.max_retries,
                            wait_time,
                            exc,
                        )
                        await asyncio.sleep(wait_time)
                        continue
                    logger.info(
                        "HTTP GET %s stopped after attempt %d/%d on %s: "
                        "budget cannot fit another attempt",
                        log_url,
                        attempt + 1,
                        self.max_retries,
                        type(exc).__name__,
                    )
                self.last_failure = FetchFailure("transport", None, type(exc).__name__)
                logger.warning(
                    "HTTP GET %s failed after %d attempts: %s",
                    log_url,
                    attempt + 1,
                    exc,
                )
                return None, None
            except Exception as exc:
                self.last_failure = FetchFailure("exception", None, type(exc).__name__)
                logger.warning(
                    "HTTP GET %s raised unexpected exception: %s",
                    log_url,
                    exc,
                    exc_info=True,
                )
                return None, None
        return None, None

    def _settle(
        self,
        resp: httpx.Response,
        log_url: str,
        ok_statuses: frozenset[int] | set[int] | None,
        quiet_statuses: frozenset[int] | set[int] | None,
    ) -> httpx.Response | None:
        """Apply the caller's status rules to a final response; record ``last_failure``."""
        if ok_statuses and resp.status_code in ok_statuses:
            if resp.status_code >= 400:
                _log_expected_status(log_url, resp)
            self.last_failure = None
            return resp
        if resp.status_code >= 400:
            self.last_failure = FetchFailure("http", resp.status_code, resp.reason_phrase or "")
            if quiet_statuses and resp.status_code in quiet_statuses:
                _log_expected_status(log_url, resp)
                return None
            logger.warning(
                "HTTP GET %s failed with status %d: %s",
                log_url,
                resp.status_code,
                _sanitize_error_body(resp.content, resp.headers.get("content-type", "")),
            )
            return None
        self.last_failure = None
        return resp

    def _deadline_timeout(self, attempt_timeout: float, remaining: float) -> httpx.Timeout:
        """One attempt's httpx timeout with ``remaining`` seconds left before the deadline.

        The deadline is a ceiling, never a floor: a request_timeout shorter
        than the time left still wins. Per-phase, and the connect bound is
        preserved rather than re-raised to the whole remaining budget -- a
        scalar min(request_timeout, remaining) here is what let one dead host
        consume a full 30 s ceiling in a single connect.
        """
        return httpx.Timeout(
            connect=min(float(self.settings.connect_timeout_s), remaining),
            read=min(attempt_timeout, remaining),
            write=min(attempt_timeout, remaining),
            pool=min(attempt_timeout, remaining),
        )

    async def _send_following(
        self,
        url: str,
        headers: dict[str, str] | None,
        timeout: httpx.Timeout | None,
        host_key: str,
        deadline: float | None,
        attempt_timeout: float,
    ) -> httpx.Response:
        """GET ``url`` with ``timeout`` (None: the client's), following redirects one hop at a time.

        Before a hop leaves ``host_key``'s bucket, ``_wait_out_pause`` holds it
        to its destination's pause. A hop that had to wait gets a timeout
        recomputed from what is left of ``deadline``. Raises ``_HopHeld`` for a
        hop that cannot be sent, and ``httpx.TooManyRedirects`` past the
        client's ``max_redirects``, as httpx's own redirect loop does.
        """
        kwargs: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
        request = self.client.build_request("GET", url, headers=headers, **kwargs)
        hops = 0
        while True:
            resp = await self.client.send(request, follow_redirects=False)
            hop = resp.next_request
            if hop is None:
                return resp
            hops += 1
            if hops > self.client.max_redirects:
                raise httpx.TooManyRedirects("Exceeded maximum allowed redirects.", request=hop)
            hop_key = _host_key(hop.url.host)
            if hop_key != host_key and await self._wait_out_pause(hop_key, deadline):
                if deadline is not None:
                    hop.extensions["timeout"] = self._deadline_timeout(
                        attempt_timeout, deadline - time.monotonic()
                    ).as_dict()
            request = hop

    async def _wait_out_pause(self, host_key: str, deadline: float | None) -> bool:
        """Sleep through a throttle on ``host_key``; True when it slept.

        Read-only: a host with no bucket is not paused and gets none. Raises
        ``_HopHeld`` while the host is short-circuited, or when its throttle
        would end at or after ``deadline``.
        """
        slept = False
        while True:
            status = self._rate_limited_status(host_key)
            if status is not None:
                raise _HopHeld(host_key, status)
            with self._limiters_lock:
                limiter = self._limiters.get(host_key)
            until = 0.0 if limiter is None else limiter.throttled_until
            wait = until - time.monotonic()
            if wait <= 0.0:
                return slept
            if deadline is not None and until >= deadline:
                raise _HopHeld(host_key, None)
            await asyncio.sleep(wait)
            slept = True

    def _curl_timeout(
        self, attempt_timeout: float, deadline: float | None
    ) -> tuple[float, float] | None:
        """curl's (connect, read) pair for one fallback attempt; None when too little time is left.

        curl caps the whole transfer at connect + read, so the pair splits
        ``min(attempt_timeout, time left)`` instead of adding to it. Under
        ``CURL_MIN_TIMEOUT_S`` left gives None, since curl would read it as no limit.
        """
        total = attempt_timeout
        if deadline is not None:
            total = min(total, deadline - time.monotonic())
        if total < CURL_MIN_TIMEOUT_S:
            return None
        connect = min(float(self.settings.connect_timeout_s), total)
        return connect, total - connect

    async def _take_turn(
        self, url: str, limiter: AsyncRateLimiter, latest: float | None, log_url: str, what: str
    ) -> bool:
        """Acquire ``limiter`` for one fallback request to ``url``; False, logged, when declined.

        Declined, with nothing claimed, when the turn would start at or after
        ``latest``, or while the host is short-circuited by a long Retry-After:
        a sibling may install one after this call's ladder checked, or while
        this turn waits.
        """
        host_key = _host_key(urllib.parse.urlparse(url).hostname)
        if self._rate_limited_status(host_key) is not None:
            reason = "its host is rate-limited"
        elif not await limiter.acquire_before(math.inf if latest is None else latest):
            reason = "no budget left"
        elif self._rate_limited_status(host_key) is not None:
            reason = "its host is rate-limited"
        else:
            return True
        logger.info("HTTP GET %s: not %s: %s", log_url, what, reason)
        return False

    def _back_off(self, resp: httpx.Response) -> None:
        """Hold back the host that told a fallback request to wait (``_asks_to_wait``), as the ladder would.

        Nothing retries the request.
        """
        answered = _host_key(resp.url.host)
        retry_after = _parse_retry_after(resp)
        if retry_after is not None and retry_after > MAX_RETRY_AFTER:
            self._mark_rate_limited(answered, retry_after, resp.status_code)
        elif resp.status_code == 429:
            self._limiter_for(answered).throttle(max(retry_after or 0.0, self.min_429_wait))
        elif retry_after is not None:
            self._limiter_for(answered).throttle(retry_after)

    async def _refusal_fallback(
        self,
        url: str,
        headers: dict[str, str] | None,
        original: httpx.Response | None,
        *,
        ok_statuses: frozenset[int] | set[int] | None,
        quiet_statuses: frozenset[int] | set[int] | None,
        deadline: float | None,
        request_timeout: float | None,
    ) -> httpx.Response | None:
        """Try ``url`` as each identity after the ladder ended refused.

        When an identity met a Cloudflare challenge and a solver is
        configured, one more attempt reuses the clearance it produces for the
        URL that challenge was served at. Returns the first answer that is not
        a refusal, settled like a ladder response; an answer telling the
        client to wait ends the fallback the same way. Otherwise returns
        ``original`` and leaves ``last_failure`` as the ladder set it.
        """
        log_url = redact_url(url)
        limiter = self._limiter_for_url(url)
        attempt_timeout = float(
            self.settings.request_timeout if request_timeout is None else request_timeout
        )
        challenged: str | None = None
        for identity in IDENTITIES:
            resp = await self._attempt_as(
                identity, url, headers, limiter, attempt_timeout, deadline, log_url
            )
            if resp is None:
                continue
            if not is_refusal(resp) or _asks_to_wait(resp):
                return self._settle(resp, f"{log_url} (as {identity.name})", ok_statuses, quiet_statuses)
            if challenged is None and is_cloudflare_challenge(resp):
                challenged = str(resp.url)
        if challenged is not None and self.cf_solver is not None:
            resp = await self._attempt_with_clearance(
                self.cf_solver,
                challenged,
                _headers_after_redirect(url, challenged, headers),
                attempt_timeout,
                deadline,
            )
            if resp is not None and not is_refusal(resp):
                return self._settle(
                    resp, f"{redact_url(challenged)} (as cf-clearance)", ok_statuses, quiet_statuses
                )
        return original

    async def _attempt_as(
        self,
        identity: Identity,
        url: str,
        headers: dict[str, str] | None,
        limiter: AsyncRateLimiter,
        attempt_timeout: float,
        deadline: float | None,
        log_url: str,
    ) -> httpx.Response | None:
        """One fallback request as ``identity``; None when it raised or was never sent (no turn or budget).

        A Silverchair autologin replay takes a limiter turn of its own. An
        answer telling the client to wait (``_asks_to_wait``) backs its host
        off before it is returned.
        """
        if not await self._take_turn(url, limiter, deadline, log_url, f"trying as {identity.name}"):
            return None
        timeout = self._curl_timeout(attempt_timeout, deadline)
        if timeout is None:
            logger.info("HTTP GET %s: not trying as %s: no budget left", log_url, identity.name)
            return None

        def replay_turn() -> Awaitable[bool]:
            return self._take_turn(url, limiter, deadline, log_url, f"replaying {identity.name}'s autologin")

        try:
            resp = await fetch_as(identity, url, headers, timeout, before_replay=replay_turn)
        except CurlError as exc:
            logger.info("HTTP GET %s as %s raised %s: %s", log_url, identity.name, type(exc).__name__, exc)
            return None
        except Exception as exc:
            logger.warning(
                "HTTP GET %s as %s raised unexpected exception: %s",
                log_url,
                identity.name,
                exc,
                exc_info=True,
            )
            return None
        logger.info("HTTP GET %s as %s answered with status %d", log_url, identity.name, resp.status_code)
        if _asks_to_wait(resp):
            self._back_off(resp)
        return resp

    async def _attempt_with_clearance(
        self,
        solver: CloudflareSolver,
        url: str,
        headers: dict[str, str] | None,
        attempt_timeout: float,
        deadline: float | None,
    ) -> httpx.Response | None:
        """Solve the Cloudflare challenge served at ``url``, then request it again with the clearance.

        ``url`` is where an identity met the challenge, which a redirect may
        have moved off the requested host, so the solve, its limiter turns
        and the reuse all go to the host that served it. A URL carrying a
        credential is not solved: the solver's command line, which any local
        user can read, would show it.

        Solves for one host run one at a time: the next takes its limiter turn
        only once the previous solve has ended, so two solves never send their
        request bursts together, and it stops waiting when the time left would
        be too short for a solve. The solver's own requests reach the host, so
        a solve takes a limiter turn before it queues for a solver slot, and
        launches only if no sibling has throttled or short-circuited the host
        since. The turn is not taken inside the slot: a wait on one host would
        idle a slot every host shares. A solve that ends on a 429, which
        cf-solve reports as cleared, backs the host off instead of being reused.
        """
        log_url = redact_url(url)
        if log_url != url:
            logger.info("HTTP GET %s: not solving its challenge: its URL carries a credential", log_url)
            return None
        limiter = self._limiter_for_url(url)
        latest = None if deadline is None else deadline - SOLVE_MIN_BUDGET_S
        host_key = _host_key(urllib.parse.urlparse(url).hostname)
        solving = self._solve_locks.setdefault(host_key, asyncio.Lock())
        try:
            async with asyncio.timeout(None if latest is None else latest - time.monotonic()):
                await solving.acquire()
        except TimeoutError:
            logger.info("HTTP GET %s: not solving its challenge: its host's previous solve outlasted the budget", log_url)
            return None
        try:
            if not await self._take_turn(url, limiter, latest, log_url, "solving its challenge"):
                return None

            def ready() -> bool:
                if limiter.throttled_until <= time.monotonic() and self._rate_limited_status(host_key) is None:
                    return True
                logger.info("HTTP GET %s: not solving its challenge: its host was throttled while it queued", log_url)
                return False

            clearance = await solver.clearance(
                url, SOLVE_MAX_WAIT_S, log_url=log_url, deadline=deadline, ready=ready
            )
        finally:
            solving.release()
        if clearance is None:
            return None
        if clearance.status == 429:
            logger.info("HTTP GET %s: not reusing the clearance: the solver was answered 429", log_url)
            limiter.throttle(self.min_429_wait)
            return None
        if clearance.status in (301, 302, 303, 307, 308):
            logger.info(
                "HTTP GET %s: not reusing the clearance: solver ended on a redirect (%d)",
                log_url,
                clearance.status,
            )
            return None
        # The clearance's headers win: its cookie is valid only alongside them.
        sent = dict(clearance.headers)
        taken = {name.lower() for name in sent}
        sent.update((k, v) for k, v in (headers or {}).items() if k.lower() not in taken)
        identity = Identity(
            "cf-clearance", impersonate=CLEARANCE_IMPERSONATE, user_agent=clearance.user_agent
        )
        return await self._attempt_as(identity, url, sent, limiter, attempt_timeout, deadline, log_url)

    async def get_bytes(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        quiet_statuses: frozenset[int] | set[int] | None = None,
        bot_fallback: bool = False,
        deadline: float | None = None,
    ) -> bytes | None:
        resp = await self.get(
            url,
            headers=headers,
            params=params,
            quiet_statuses=quiet_statuses,
            bot_fallback=bot_fallback,
            deadline=deadline,
        )
        if resp is not None and resp.status_code == 200:
            if not self._is_unexpected_html(resp):
                return resp.content
        return None

    async def aclose(self) -> None:
        await self.client.aclose()
