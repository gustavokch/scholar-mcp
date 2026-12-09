import asyncio
import logging
import re
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from scholar_mcp.config import Settings
from scholar_mcp.models import FullTextResponse, IdentifierMap
from scholar_mcp.parsers.pdf import pdf_bytes_to_text
from scholar_mcp.providers.base import BaseProvider, MIN_USEFUL_CHARS
from scholar_mcp.utils.browser import (
    goto_tolerant,
    looks_like_cloudflare_challenge,
    read_content_settled,
)
from scholar_mcp.utils.http import AsyncHttpClient

logger = logging.getLogger(__name__)

_CAMOUFOX_MAX_MIRRORS = 3
_CAMOUFOX_TOTAL_TIMEOUT = 20
_CAMOUFOX_GOTO_TIMEOUT_MS = 15000
# After an aborted goto, how long one mirror may keep reading for the
# Cloudflare interstitial to hand back the page. Up to _CAMOUFOX_MAX_MIRRORS
# mirrors share _CAMOUFOX_TOTAL_TIMEOUT, so a mirror whose interstitial never
# clears must not spend more than its share. Not measured against live mirrors.
_CAMOUFOX_INTERSTITIAL_CLEAR_MS = 5000

# Ceiling on a mirror's failure count. The count only orders the mirror list, so
# anything above "worse than every healthy mirror" buys nothing and just delays
# a recovered mirror's climb back to the head.
MAX_MIRROR_PENALTY = 5

# Statuses that mean "this host looked at the Referer and said no". Anything else
# (transport error, timeout, 5xx, 429, other 4xx) is a failed request, not a
# rejected header, and must not buy a second retry ladder.
_REFERER_REJECTED_STATUSES = frozenset({401, 403})

_HTML_TITLE = re.compile(r"<title\b[^>]*>([^<]*)</title\s*>", re.IGNORECASE)


def _is_verification_page(html: str) -> bool:
    """Distinguish a verification interstitial from an article that embeds a widget."""
    turnstile = "challenges.cloudflare.com/turnstile/" in html
    altcha = "altcha.min.js" in html
    if not (turnstile or altcha):
        return False
    match = _HTML_TITLE.search(html)
    if match is None:
        return False
    title = match[1].strip().casefold()
    return (turnstile and title.partition(" - ")[0] == "verification") or (
        altcha and ("robot check" in title or "проверка на робота" in title)
    )


def _normalize_pdf_url(url: str, base_url: str | None = None) -> str:
    url = url.split("#")[0]
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://") or url.startswith("https://"):
        return url
    if base_url:
        return urljoin(base_url, url)
    return url


def _landing_url(page_url: str | None, fallback: str) -> str:
    """URL the mirror actually landed on: sent as ``Referer`` and used as the base
    for relative PDF paths. Falls back to ``fallback`` when ``page_url`` is unusable.

    ``page.url`` is ``"about:blank"`` when navigation landed nowhere, and that
    value would both send a meaningless header and mis-resolve a relative PDF
    path through ``urljoin``.
    """
    if page_url and page_url.startswith(("http://", "https://")):
        return page_url
    return fallback


def _extract_pdf_url(html: str, base_url: str | None = None) -> str | None:
    """Extract the PDF URL from a mirror's DOI landing page."""
    if not html:
        return None

    try:
        soup = BeautifulSoup(html, "html.parser")

        iframe = soup.find("iframe")
        if iframe and iframe.get("src") and ".pdf" in iframe["src"]:
            return _normalize_pdf_url(iframe["src"], base_url)

        embed = soup.find("embed")
        if embed and embed.get("src") and ".pdf" in embed["src"]:
            return _normalize_pdf_url(embed["src"], base_url)

        for tag in soup.find_all(attrs={"onclick": True}):
            m = re.search(
                r"location\.href=['\"]([^'\"]+\.pdf[^'\"]*)['\"]",
                tag["onclick"].replace("\\/", "/"),
            )
            if m:
                return _normalize_pdf_url(m.group(1), base_url)

        for match in re.findall(r'((?:https?:)?//[^\s"\'<>]+\.pdf)', html):
            return _normalize_pdf_url(match, base_url)
    except Exception:
        pass

    return None


class MirrorProvider(BaseProvider):
    """Multi-mirror DOI scraper and PDF text extractor over ``FULLTEXT_MIRRORS``."""

    tier: str = "mirror"

    def __init__(
        self,
        http_client: AsyncHttpClient,
        mirrors: list[str] | None = None,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(http_client)
        self.settings = settings or Settings.load()
        self.mirrors = mirrors if mirrors is not None else list(self.settings.fulltext_mirrors)
        # Failure memory: a mirror that fails gets +1; iteration order is a
        # stable sort on penalties, so known-bad mirrors sink to the tail
        # while zero-penalty mirrors keep config order. Success pops the entry.
        self._mirror_penalties: dict[str, int] = {}

    async def _get_pdf_bytes(
        self,
        pdf_url: str,
        referer: str | None,
        *,
        allow_bare_retry: bool = True,
        deadline: float | None = None,
    ) -> bytes | None:
        """Fetch raw PDF bytes, preferring a landing-page ``Referer``.

        Some PDF hosts require the header; others use hotlink
        protection that rejects a foreign one while accepting a bare request.
        Only a refusal -- 401/403, or a 200 page ``is_unexpected_html``
        recognises as a bot challenge -- gets one retry without the header,
        and only when ``allow_bare_retry`` is set. A request that never
        completed is not a Referer problem, and ``get`` has already spent its
        own retry ladder on it, so it falls through to the next mirror
        instead. Only a request without a Referer opts into the bot-protection
        fallback, so it runs at most once per PDF. ``deadline`` (a
        ``time.monotonic()`` value) bounds every request, the fallback's included.
        """
        if not referer:
            return await self.http_client.get_bytes(pdf_url, bot_fallback=True, deadline=deadline)

        resp = await self.http_client.get(
            pdf_url,
            headers={"Referer": referer},
            ok_statuses=_REFERER_REJECTED_STATUSES,
            deadline=deadline,
        )
        if resp is None:
            return None
        if resp.status_code in _REFERER_REJECTED_STATUSES or self.http_client.is_unexpected_html(
            resp
        ):
            if not allow_bare_retry:
                return None
            return await self.http_client.get_bytes(pdf_url, bot_fallback=True, deadline=deadline)
        return resp.content

    async def _fetch_via_camoufox(
        self,
        clean_doi: str,
        *,
        blocked_mirrors: set[str] | None = None,
    ) -> tuple[bytes | None, str | None]:
        """Browser-driven scrape using Camoufox (anti-detection Firefox)
        when plain HTTP requests are blocked by upstream Cloudflare/bot-guards."""
        mirrors = self.mirrors
        if blocked_mirrors:
            mirrors = [mirror for mirror in mirrors if mirror not in blocked_mirrors]
        if not mirrors:
            return None, None
        try:
            from camoufox.async_api import AsyncCamoufox
        except ImportError:
            return None, None

        async def _try_mirrors() -> tuple[bytes | None, str | None]:
            async with AsyncCamoufox(headless=True) as browser:
                page = await browser.new_page()
                for mirror in mirrors[:_CAMOUFOX_MAX_MIRRORS]:
                    mirror_url = f"{mirror.rstrip('/')}/{clean_doi}"
                    try:
                        aborted = await goto_tolerant(
                            page, mirror_url, _CAMOUFOX_GOTO_TIMEOUT_MS
                        )
                        # An aborted goto means an interstitial is mid-challenge:
                        # keep reading until it hands back the page. A clean goto
                        # keeps the single read, so a blocked mirror is skipped at
                        # once instead of spending the budget its siblings share.
                        content = await read_content_settled(
                            page,
                            _CAMOUFOX_INTERSTITIAL_CLEAR_MS if aborted else 0,
                            ready=lambda html: not looks_like_cloudflare_challenge(html),
                        )
                        page_referer = _landing_url(page.url, mirror_url)
                        if _is_verification_page(content):
                            logger.info("Mirror %s requires verification", urlsplit(page_referer).hostname)
                            continue
                        pdf_url = _extract_pdf_url(content, base_url=page_referer)
                        if not pdf_url:
                            continue

                        pdf_headers = {"Referer": page_referer}
                        browser_refused = False
                        try:
                            resp = await page.request.get(
                                pdf_url, headers=pdf_headers, timeout=15000
                            )
                            if resp.status == 200:
                                b = await resp.body()
                                if b and b.startswith(b"%PDF-"):
                                    return b, pdf_url
                            else:
                                # A real browser session was already refused; a bare
                                # httpx request has strictly less to offer than it did.
                                browser_refused = True
                        except Exception:
                            pass

                        pdf_bytes = await self._get_pdf_bytes(
                            pdf_url,
                            page_referer,
                            allow_bare_retry=not browser_refused,
                            deadline=deadline,
                        )
                        if pdf_bytes and pdf_bytes.startswith(b"%PDF-"):
                            return pdf_bytes, pdf_url
                    except Exception:
                        continue
            return None, None

        # The requests inside end themselves before the alarm below cuts them off.
        deadline = time.monotonic() + _CAMOUFOX_TOTAL_TIMEOUT
        try:
            return await asyncio.wait_for(
                _try_mirrors(), timeout=_CAMOUFOX_TOTAL_TIMEOUT
            )
        except Exception:
            return None, None

    async def fetch_pdf_bytes(
        self,
        ids: IdentifierMap,
    ) -> tuple[bytes | None, str | None]:
        """Attempt to fetch raw PDF bytes across the configured mirrors, returning (bytes, pdf_url)."""
        if not self.mirrors or not ids.doi or not ids.doi.strip():
            return None, None

        clean_doi = ids.doi.strip()
        blocked_mirrors: set[str] = set()

        async def _try_mirror(mirror: str) -> tuple[bytes, str] | None:
            # The requests end themselves before the caller's mirror_timeout_s
            # alarm cuts them off, so a solve never starts that it would kill.
            deadline = time.monotonic() + self.settings.mirror_timeout_s
            mirror_url = f"{mirror.rstrip('/')}/{clean_doi}"
            resp = await self.http_client.get(mirror_url, bot_fallback=True, deadline=deadline)
            if resp is None or resp.status_code != 200:
                return None
            html = resp.text
            if _is_verification_page(html):
                logger.info("Mirror %s requires verification", resp.url.host)
                blocked_mirrors.add(mirror)
                return None

            final_page_url = _landing_url(str(resp.url), mirror_url)
            pdf_url = _extract_pdf_url(html, base_url=final_page_url)
            if not pdf_url:
                return None

            pdf_bytes = await self._get_pdf_bytes(pdf_url, final_page_url, deadline=deadline)
            if pdf_bytes and pdf_bytes.startswith(b"%PDF-"):
                return pdf_bytes, pdf_url
            return None

        ordered = sorted(self.mirrors, key=lambda m: self._mirror_penalties.get(m, 0))
        # The tier as a whole is bounded, not only each mirror: 7 mirrors x
        # the per-mirror ceiling would outlast the 45 s waterfall budget.
        # Once the tier deadline passes, no new mirror is started.
        tier_budget = float(
            getattr(self.settings, "mirror_tier_timeout_s", 0.0) or 0.0
        )
        tier_start = time.monotonic()
        for mirror in ordered:
            if tier_budget > 0 and time.monotonic() - tier_start >= tier_budget:
                break
            try:
                result = await asyncio.wait_for(
                    _try_mirror(mirror), timeout=self.settings.mirror_timeout_s
                )
            except Exception:
                # TimeoutError included: this is ordering metadata, not
                # an error channel, so every failure mode demotes the mirror.
                result = None
            if result is not None:
                self._mirror_penalties.pop(mirror, None)
                return result
            # Capped: the penalty only has to order the list, and an uncapped
            # counter in a long-lived server climbs forever while a mirror that
            # comes back still has to claw its way down from that count.
            self._mirror_penalties[mirror] = min(
                self._mirror_penalties.get(mirror, 0) + 1, MAX_MIRROR_PENALTY
            )

        if self.settings.enable_browser_fallback:
            camoufox_bytes, camoufox_url = await self._fetch_via_camoufox(
                clean_doi, blocked_mirrors=blocked_mirrors
            )
            if camoufox_bytes:
                return camoufox_bytes, camoufox_url

        return None, None

    async def fetch_full_text(self, ids: IdentifierMap) -> FullTextResponse | None:
        if not ids.doi or not ids.doi.strip():
            return None

        pdf_bytes, pdf_url = await self.fetch_pdf_bytes(ids)
        if not pdf_bytes:
            return None

        text = pdf_bytes_to_text(pdf_bytes)
        if len(text.strip()) < MIN_USEFUL_CHARS:
            return None

        return FullTextResponse(
            status="full_text",
            source="mirror",
            format="text",
            content=text,
            total_chars=len(text),
            doi=ids.doi,
            pmid=ids.pmid,
            pmcid=ids.pmcid,
            url=pdf_url,
        )
