import asyncio
import logging
import random
import re
from urllib.parse import urlencode
from bs4 import BeautifulSoup

from scholar_mcp.config import Settings
from scholar_mcp.medical.guidelines import same_guideline
from scholar_mcp.medical.models import MedicalArticle, PediatricGuideline
from scholar_mcp.medical.pubmed import MedicalPubMedClient
from scholar_mcp.utils.browser import (
    goto_tolerant,
    looks_like_cloudflare_challenge,
    read_content_settled,
)
from scholar_mcp.utils.http import AsyncHttpClient, FetchError
from scholar_mcp.utils.sqlite_cache import CacheMetadata, SQLiteCacheManager

AAP_BASE = "https://publications.aap.org"
# AAP moved search to a Solr-backed /search-results page; the old
# /pediatrics/search endpoint 404s.
AAP_URL = "https://publications.aap.org/pediatrics/search-results"

AAP_ITEM_SELECTORS = ".item-container, .search-result, .result-item, .article-item, article, .publication-item"
# select_one() with a comma list matches in document order, not selector
# order, so priority has to be expressed by trying one selector at a time.
TITLE_SELECTORS: tuple[str, ...] = (
    ".sri-title h4",
    "h4",
    "h2",
    "h3",
    ".title",
    "a.title",
)


def _select_title_el(item):
    for selector in TITLE_SELECTORS:
        el = item.select_one(selector)
        if el is not None:
            return el
    return None


def _first_href_anchor(*scopes):
    """First anchor that actually carries an href, in scope order."""
    for scope in scopes:
        if scope is None:
            continue
        for anchor in scope.find_all("a"):
            if anchor.get("href"):
                return anchor
    return None


DESC_SELECTORS = ".description, .summary, .abstract, p"

AGE_RANGE_RE = re.compile(
    r"(\d+\s*(?:-|\s*to\s*)\s*\d+\s*(?:months?|years?|days?))",
    re.IGNORECASE,
)
AGE_TERM_RE = re.compile(
    r"(infant|toddler|preschool|school-age|adolescent|under-five|under 5|neonatal|newborn)",
    re.IGNORECASE,
)
YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")

# Browser-fallback budget. The AAP host sits behind Cloudflare, so the
# challenge needs time to settle, but search_aap_guidelines is an MCP tool
# with no caller-side ceiling — same bounded camoufox block as providers/mirrors.py.
_NAV_TIMEOUT_MS = 15000
# Condition-based challenge budget: poll until the interstitial hands back
# a real page (observed ~10s), not a fixed sleep that fires mid-challenge.
_CHALLENGE_CLEAR_MS = 20000
_CHALLENGE_POLL_MS = 500
# A challenge-free page can hand back its shell at DOMContentLoaded and render
# the result list afterwards; this is how long the first pass waits for items.
_RESULTS_SETTLE_MS = 5000
_POST_RENAV_SETTLE_MS = 3000
# Ceiling for one scrape: the longest path (two navigations, the
# challenge-clear poll, the re-navigation settle) with every phase at its cap,
# plus headroom for the browser launch. The fixed 45 s this replaces was that
# sum (38 s) plus 7 s while the challenge budget was 5 s; raising the budget to
# 20 s left the caps summing past the ceiling.
_CAMOUFOX_LAUNCH_HEADROOM_S = 7.0
_CAMOUFOX_TOTAL_TIMEOUT_S = (
    2 * _NAV_TIMEOUT_MS + _CHALLENGE_CLEAR_MS + _POST_RENAV_SETTLE_MS
) / 1000 + _CAMOUFOX_LAUNCH_HEADROOM_S

logger = logging.getLogger(__name__)


def _extract_age_group(text: str) -> str:
    if not text:
        return ""
    m_range = AGE_RANGE_RE.search(text)
    if m_range:
        return m_range.group(0)
    m_term = AGE_TERM_RE.search(text)
    if m_term:
        return m_term.group(0)
    return ""

PEDIATRIC_JOURNALS = [
    "Pediatrics",
    "JAMA Pediatrics",
    "The Journal of Pediatrics",
    "Pediatric Research",
    "Archives of Disease in Childhood",
    "European Journal of Pediatrics",
    "Pediatric Clinics of North America",
]

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
)

# English function words plus the ubiquitous "children"/"child", which appear
# in nearly every AAP title and so carry zero discriminating power. The
# scrape-junk filter subtracts these before requiring token overlap.
ENGLISH_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "the", "and", "or", "of", "in", "on", "for", "to",
        "with", "by", "is", "are", "was", "were", "be", "been", "at",
        "from", "as", "it", "its", "per", "vs", "children", "child",
    }
)

# High-frequency clinical vocabulary: a title sharing exactly ONE such token
# with the query (e.g. only "health") still matches half the index, so the
# two-token rule must keep applying. A rare single token ("tubes",
# "tympanostomy") is discriminating and a 1-token match on it is kept.
COMMON_CLINICAL_TOKENS: frozenset[str] = frozenset(
    {
        "care", "health", "clinical", "pediatric", "management", "disease",
        "disorder", "disorders", "treatment", "guideline", "guidelines",
        "practice", "screening", "prevention", "diagnosis",
    }
)


async def _cache_if_any(
    cache: SQLiteCacheManager,
    key: str,
    items: list[PediatricGuideline],
    source: str,
) -> None:
    """Cache a non-empty result only.

    An empty result is a valid answer but must not be cached as success: a
    transient scrape failure indistinguishable from "no match" would
    otherwise poison the TTL.
    """
    if items:
        await cache.set(key, [g.to_dict() for g in items], source=source)


# AAP document-type markers as they appear in Pediatrics titles.
_AAP_CATEGORY_RE = re.compile(
    r"\b(Clinical Practice Guideline|Clinical Report|Policy Statement|Technical Report)\b",
    re.IGNORECASE,
)


def _aap_category(title: str) -> str:
    """The AAP document type named in ``title``, or "" when it names none."""
    match = _AAP_CATEGORY_RE.search(title)
    return match.group(1).title() if match else ""


def _dedupe_guidelines(items: list[PediatricGuideline]) -> list[PediatricGuideline]:
    """First copy of each guideline (see ``same_guideline``)."""
    unique: list[PediatricGuideline] = []
    for g in items:
        if not any(
            same_guideline(g.title, kept.title, year_a=g.year, year_b=kept.year)
            for kept in unique
        ):
            unique.append(g)
    return unique


class PediatricsEngine:
    def __init__(
        self,
        http_client: AsyncHttpClient,
        cache: SQLiteCacheManager,
        settings: Settings,
        pubmed: MedicalPubMedClient | None = None,
        jitter_range: tuple[float, float] | None = (1.0, 3.0),
    ) -> None:
        self.http_client = http_client
        self.cache = cache
        self.settings = settings
        self.pubmed = pubmed or MedicalPubMedClient(http_client, cache, settings)
        self.jitter_range = jitter_range

    @staticmethod
    def _matches_query(title: str, query_tokens: set[str]) -> bool:
        """True when the title shares at least one word with the query."""
        return bool(query_tokens & set(re.findall(r"\w+", title.lower())))

    def _filter_matches(
        self, results: list[PediatricGuideline], query: str
    ) -> list[PediatricGuideline]:
        """Drop SPA navigation junk whose title shares no substantive word with the query.

        Scrape pages render static navigation items regardless of the query,
        and titles like "Care of Children in Practice Settings" share only
        stopwords ("of", "in", "children") with any query. A result is kept
        only when its title overlaps the query's substantive tokens (stopwords
        stripped, tokens under 3 chars dropped) by at least two, or by all of
        them when fewer than two remain. When nothing substantive survives,
        the old any-token rule applies.
        """
        query_tokens = set(re.findall(r"\w+", query.lower()))
        substantive = {t for t in query_tokens if t not in ENGLISH_STOPWORDS and len(t) >= 3}
        if not substantive:
            return [g for g in results if self._matches_query(g.title, query_tokens)]
        threshold = min(2, len(substantive))
        kept: list[PediatricGuideline] = []
        for g in results:
            title_tokens = set(re.findall(r"\w+", g.title.lower()))
            overlap = title_tokens & substantive
            if len(overlap) >= threshold:
                kept.append(g)
            elif len(overlap) == 1 and not (overlap & COMMON_CLINICAL_TOKENS):
                # Single rare-token matches ("Tympanostomy Tubes" for "ear
                # tubes in children") are the whole result for short
                # queries; dropping them loses the right guideline. Generic
                # single tokens ("health") still require the full threshold.
                kept.append(g)
        return kept

    def _parse_guideline_items(
        self,
        html_text: str,
        item_selectors: str,
        base_url: str,
        source: str,
    ) -> list[PediatricGuideline]:
        soup = BeautifulSoup(html_text, "html.parser")
        guidelines: list[PediatricGuideline] = []

        for item in soup.select(item_selectors):
            title_el = _select_title_el(item)
            # Raw get_text() keeps the document whitespace between nested
            # Solr highlight nodes (so <strong>Oppositional</strong>
            # <strong>Defiant</strong> stays separated) without inventing a
            # space where a highlight splits a word mid-token
            # (<strong>Oppo</strong>sitional); the collapse below tidies
            # newlines and indentation.
            title = (
                re.sub(r"\s+", " ", title_el.get_text()).strip()
                if title_el
                else ""
            )
            if not title or len(title) <= 10:
                continue

            link = _first_href_anchor(title_el, item)
            href = link.get("href", "") if link else ""
            if href:
                item_url = href if href.startswith("http") else (base_url.rstrip("/") + "/" + href.lstrip("/"))
            else:
                item_url = base_url

            desc_el = item.select_one(DESC_SELECTORS)
            description = (desc_el.get_text(" ", strip=True) if desc_el else "")[:300]

            age_group = _extract_age_group(title) or _extract_age_group(description)

            m_year = YEAR_RE.search(title) or (YEAR_RE.search(description) if description else None)
            year = m_year.group(0) if m_year else ""

            category = "Preventive Care" if source == "bright-futures" else "Policy Statement"

            guidelines.append(
                PediatricGuideline(
                    title=title,
                    organization="American Academy of Pediatrics",
                    url=item_url,
                    source=source,
                    year=year,
                    description=description,
                    age_group=age_group,
                    category=category,
                )
            )
        return guidelines

    async def _scrape_html(
        self,
        url: str,
        params: dict[str, str],
        item_selectors: str,
        base_url: str,
        source: str,
    ) -> tuple[list[PediatricGuideline], bool]:
        """Scrape one guideline source.

        Returns the guidelines and whether the fetch failed, so callers can
        distinguish an unreachable source from one that genuinely has no match.
        """
        if self.jitter_range:
            await asyncio.sleep(random.uniform(*self.jitter_range))

        try:
            resp = await self.http_client.get(
                url,
                params=params,
                headers={"User-Agent": BROWSER_UA},
                bot_fallback=True,
            )
            if resp is None:
                raise FetchError("guideline page request failed")
            html_text = resp.text
        except Exception:
            logger.warning("Pediatric guideline scrape failed for %s", url, exc_info=True)
            return [], True

        return self._parse_guideline_items(html_text, item_selectors, base_url, source), False

    @staticmethod
    async def _settle(page, result_selector: str, timeout_ms: int) -> None:
        """Block until result items render.

        wait_for_selector already blocks for up to timeout_ms, so a miss needs
        no extra sleep: it means a challenge page or markup we do not
        recognise, which the caller detects from the content itself."""
        try:
            await page.wait_for_selector(result_selector, timeout=timeout_ms)
        except Exception:
            logger.debug(
                "No %s within %dms; treating the page as unrendered",
                result_selector,
                timeout_ms,
                exc_info=True,
            )

    async def _camoufox_scrape(
        self,
        url: str,
        query: str,
        item_selectors: str,
        base_url: str,
        source: str,
    ) -> list[PediatricGuideline]:
        """Last-resort rendered-HTML scrape for one guideline source.

        Camoufox (anti-detection Firefox) because the AAP hosts sit behind
        Cloudflare and 403 plain HTTP clients. It manages its own coherent
        fingerprint, so no custom user agent is sent."""
        from camoufox.async_api import AsyncCamoufox

        target = f"{url}?{urlencode({'q': query})}"

        async def _run() -> list[PediatricGuideline]:
            async with AsyncCamoufox(headless=True) as browser:
                page = await browser.new_page()
                await goto_tolerant(page, target, _NAV_TIMEOUT_MS)

                def _challenge_cleared(html: str) -> bool:
                    # A cleared challenge lands on the mangled URL; a challenge
                    # never served means the first read is already real content.
                    return (
                        "autologincheck" in page.url
                        or not looks_like_cloudflare_challenge(html)
                    )

                # The Cloudflare interstitial auto-redirects to a mangled URL
                # ("?autologincheck=redirected" appended to the query) that
                # 404s. Once the challenge clears, its cookie is set and a
                # clean re-navigation reaches the real results page.
                content = await read_content_settled(
                    page,
                    _CHALLENGE_CLEAR_MS,
                    _CHALLENGE_POLL_MS,
                    ready=_challenge_cleared,
                )
                first = self._parse_guideline_items(
                    content, item_selectors, base_url, source
                )
                if page.url == target and not looks_like_cloudflare_challenge(content):
                    if first:
                        return first
                    # No interstitial and no items yet: the list may render
                    # after DOMContentLoaded, so wait for it before giving up.
                    await self._settle(page, item_selectors, _RESULTS_SETTLE_MS)
                    content = await read_content_settled(page, _POST_RENAV_SETTLE_MS)
                    return self._parse_guideline_items(
                        content, item_selectors, base_url, source
                    )
                await goto_tolerant(page, target, _NAV_TIMEOUT_MS)
                await self._settle(page, item_selectors, _POST_RENAV_SETTLE_MS)
                try:
                    content = await page.content()
                except Exception:
                    # Still mid-redirect after the re-navigation; keep the
                    # first pass rather than fail the whole scrape.
                    logger.debug(
                        "content unreadable after re-navigation; keeping the first pass",
                        exc_info=True,
                    )
                    content = ""
                second = self._parse_guideline_items(
                    content, item_selectors, base_url, source
                )
            return second or first

        return await asyncio.wait_for(_run(), timeout=_CAMOUFOX_TOTAL_TIMEOUT_S)

    async def _pubmed_guidelines(self, query: str) -> list[PediatricGuideline]:
        """AAP-filtered guideline search over PubMed publication types.

        Fallback for the AAP-hosted scrapes, which sit behind Cloudflare and
        fail with 403 for plain HTTP clients."""
        from scholar_mcp.medical.guidelines import GuidelinesEngine

        engine = GuidelinesEngine(self.pubmed, self.cache, self.settings)
        found, _meta = await engine.search_clinical_guidelines(
            query, organization="AAP"
        )
        out: list[PediatricGuideline] = []
        for g in found:
            out.append(
                PediatricGuideline(
                    title=g.title,
                    organization=g.organization or "American Academy of Pediatrics",
                    url=g.url,
                    source="pubmed-aap",
                    year=str(g.year or ""),
                    description=g.description,
                    age_group=_extract_age_group(f"{g.title} {g.description}"),
                    category=_aap_category(g.title),
                )
            )
        return out

    async def search_bright_futures(
        self,
        query: str,
    ) -> tuple[list[PediatricGuideline], CacheMetadata]:
        cache_key = f"bright_futures:v2:{query}"
        cached_data, meta = await self.cache.get(cache_key)
        if meta.cached and cached_data is not None:
            return [PediatricGuideline.from_dict(d) for d in cached_data], meta

        # The BF ?q= endpoint is dead: it ignores the query and returns
        # static nav HTML. Go straight to the PubMed organization=AAP
        # search instead of hitting an endpoint that never searches.
        try:
            results = await self._pubmed_guidelines(query)
        except Exception:
            logger.warning(
                "PubMed bright-futures fallback failed for %r", query,
                exc_info=True,
            )
            return [], CacheMetadata(cached=False, cache_age=0, error=True)

        # No empty caching: see _cache_if_any.
        await _cache_if_any(self.cache, cache_key, results, "bright_futures")
        return results, CacheMetadata(cached=False, cache_age=0)

    async def search_aap_policy(
        self,
        query: str,
    ) -> tuple[list[PediatricGuideline], CacheMetadata]:
        cache_key = f"aap_policy:{query}"
        cached_data, meta = await self.cache.get(cache_key)
        if meta.cached and cached_data is not None:
            return [PediatricGuideline.from_dict(d) for d in cached_data], meta

        results, errored = await self._scrape_html(
            AAP_URL,
            {"q": query},
            AAP_ITEM_SELECTORS,
            AAP_BASE,
            "aap-policy",
        )
        results = self._filter_matches(results, query)

        if errored:
            return [], CacheMetadata(cached=False, cache_age=0, error=True)

        # No empty caching: see _cache_if_any.
        await _cache_if_any(self.cache, cache_key, results, "aap_policy")
        return results, CacheMetadata(cached=False, cache_age=0)

    async def search_aap_guidelines(
        self,
        query: str,
    ) -> tuple[list[PediatricGuideline], CacheMetadata]:
        cache_key = f"aap_guidelines:v2:{query}"
        cached_data, meta = await self.cache.get(cache_key)
        if meta.cached and cached_data is not None:
            return [PediatricGuideline.from_dict(d) for d in cached_data], meta

        bf_res, aap_res = await asyncio.gather(
            self.search_bright_futures(query),
            self.search_aap_policy(query),
            return_exceptions=True,
        )
        # The bright-futures route IS the PubMed organization=AAP search (its
        # own ?q= endpoint is dead), so its unfiltered list is the PubMed
        # fallback pool: reusing it here costs no extra NCBI round-trip.
        bf_list: list[PediatricGuideline] = (
            bf_res[0] if isinstance(bf_res, tuple) else []
        )

        all_items: list[PediatricGuideline] = []
        errored = False
        for res in (bf_res, aap_res):
            if isinstance(res, tuple):
                all_items.extend(res[0])
                errored = errored or res[1].error
            else:
                # gather returned the exception instead of a result
                logger.warning("Pediatric guideline sub-search raised", exc_info=res)
                errored = True

        deduped = _dedupe_guidelines(all_items)

        # The AAP-hosted search pages are SPAs: with or without JS they render
        # static navigation items regardless of the query. Drop items that
        # share no word with the query so they neither pollute results nor
        # block the PubMed fallback below.
        deduped = self._filter_matches(deduped, query)

        # Fallback chain when both scrapes came up empty: reuse the unfiltered
        # bright-futures (PubMed) results captured above. PubMed's own
        # relevance is the filter — a valid hit titled "Acute Otitis Media"
        # shares no token with "ear infection in children", so the token
        # filter must NOT run on this list. The pubmed-aap-only block below
        # clears the stale scrape error when these land.
        if not deduped and bf_list:
            deduped = list(bf_list)

        if not deduped and self.settings.enable_browser_fallback:
            try:
                browser_items = await self._camoufox_scrape(
                    AAP_URL, query, AAP_ITEM_SELECTORS, AAP_BASE, "aap-policy"
                )
            except Exception:
                logger.warning(
                    "Browser fallback failed for %s", AAP_URL, exc_info=True
                )
                browser_items = []
            if browser_items:
                deduped = _dedupe_guidelines(self._filter_matches(browser_items, query))
                errored = False

        if deduped and all(g.source == "pubmed-aap" for g in deduped):
            # Everything came from PubMed, which never touches the
            # Cloudflare-walled AAP host: the scrape error is stale.
            errored = False

        if errored and not deduped:
            return [], CacheMetadata(cached=False, cache_age=0, error=True)

        # No empty caching: see _cache_if_any.
        await _cache_if_any(self.cache, cache_key, deduped, "guidelines")
        return deduped, CacheMetadata(cached=False, cache_age=0, error=errored)

    async def search_pediatric_literature(
        self,
        query: str,
        max_results: int = 10,
    ) -> tuple[list[MedicalArticle], CacheMetadata]:
        # v2: rows written before the journal filter survived relaxation hold
        # unfiltered PubMed results. v3: rows written before the PubMed parser
        # delegation hold DateCompleted years and cited references' DOIs.
        cache_key = f"pediatric_journals:v3:{query}:{max_results}"
        cached_data, meta = await self.cache.get(cache_key)
        if meta.cached and cached_data is not None:
            return [MedicalArticle.from_dict(d) for d in cached_data], meta

        journal_filters = " OR ".join(f'"{j}"[Journal]' for j in PEDIATRIC_JOURNALS)
        articles, pubmed_meta = await self.pubmed.search_articles(
            query, max_results=max_results, filters=journal_filters
        )

        if pubmed_meta.error and not articles:
            return [], CacheMetadata(cached=False, cache_age=0, error=True)

        await self.cache.set(
            cache_key,
            [a.to_dict() for a in articles],
            source="pediatric_journals",
        )
        return (
            articles,
            CacheMetadata(
                cached=False,
                cache_age=0,
                error=pubmed_meta.error,
                relaxed_query=pubmed_meta.relaxed_query,
            ),
        )
