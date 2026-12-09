from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import respx

from scholar_mcp.config import Settings
from scholar_mcp.medical.models import PediatricGuideline
from scholar_mcp.medical.pediatrics import PediatricsEngine
from scholar_mcp.utils.http import AsyncHttpClient
from scholar_mcp.utils.sqlite_cache import CacheMetadata, SQLiteCacheManager

BF_URL = "https://brightfutures.aap.org/Search"
AAP_URL = "https://publications.aap.org/pediatrics/search-results"


async def _engine(tmp_path: Path):
    settings = Settings.load()
    http_client = AsyncHttpClient(settings)
    cache = SQLiteCacheManager(db_path=tmp_path / "cache.db", settings=settings)
    engine = PediatricsEngine(
        http_client=http_client, cache=cache, settings=settings, jitter_range=None
    )
    return engine, cache, http_client


def _install_fake_camoufox(
    monkeypatch,
    rendered_html="",
    first_landing_url=None,
    challenge_html=None,
    hang_s=0.0,
    abort_first_goto=False,
    page_factory=None,
):
    """Fake camoufox.async_api; returns (attempts, captured_urls, exits, sleeps).

    ``first_landing_url`` simulates the Cloudflare interstitial: the first
    goto lands on a mangled redirect URL, later gotos land clean.
    ``challenge_html`` is served for the first navigation only, so a scrape
    that reads content before re-navigating sees the challenge page, not the
    results.
    ``hang_s`` makes every goto sleep, to exercise the total-timeout guard.
    ``abort_first_goto`` makes the first goto raise NS_BINDING_ABORTED, the
    race the Cloudflare interstitial causes when its own redirect aborts the
    in-flight navigation.
    ``page_factory`` replaces the default page with one the test scripts read
    by read (see ``_ScriptedPage``); the other knobs then do not apply.
    ``sleeps`` records every wait_for_timeout(ms) call, so tests can assert
    the scrape keys off rendered content instead of fixed sleeps.
    """
    import asyncio
    import sys
    import types

    from bs4 import BeautifulSoup

    attempts: list[bool] = []
    captured_urls: list[str] = []
    exits: list[bool] = []
    sleeps: list[int] = []

    class _FakePage:
        def __init__(self):
            self.url = ""
            self._nav = 0

        def _html(self):
            if challenge_html is not None and self._nav <= 1:
                return challenge_html
            return rendered_html

        async def goto(self, url, *a, **k):
            captured_urls.append(url)
            self._nav += 1
            if hang_s:
                await asyncio.sleep(hang_s)
            if abort_first_goto and self._nav == 1:
                # The production code matches on the message, not the
                # playwright Error type: this module is faked out in tests.
                raise RuntimeError(
                    "Page.goto: NS_BINDING_ABORTED; maybe frame was detached?"
                )
            self.url = (first_landing_url if self._nav == 1 else None) or url
            return None

        async def wait_for_selector(self, selector, timeout=None):
            el = BeautifulSoup(self._html(), "html.parser").select_one(selector)
            if el is None:
                raise TimeoutError(f"no element matching {selector}")
            return el

        async def wait_for_timeout(self, ms):
            sleeps.append(ms)
            return None

        async def wait_for_load_state(self, *a, **k):
            return None

        async def content(self):
            return self._html()

    class _FakeBrowser:
        async def new_page(self, *a, **k):
            return page_factory() if page_factory else _FakePage()

    class _FakeCamoufoxContext:
        async def __aenter__(self):
            attempts.append(True)
            return _FakeBrowser()

        async def __aexit__(self, *exc):
            exits.append(True)
            return False

    def _fake_async_camoufox(**launch_options):
        return _FakeCamoufoxContext()

    api_mod = types.ModuleType("camoufox.async_api")
    api_mod.AsyncCamoufox = _fake_async_camoufox
    camoufox_mod = types.ModuleType("camoufox")
    camoufox_mod.async_api = api_mod
    monkeypatch.setitem(sys.modules, "camoufox", camoufox_mod)
    monkeypatch.setitem(sys.modules, "camoufox.async_api", api_mod)
    return attempts, captured_urls, exits, sleeps


def _install_fake_playwright(monkeypatch):
    """Fake playwright.async_api that records async_playwright() attempts."""
    import sys
    import types

    attempts: list[bool] = []

    class _FakeContext:
        async def __aenter__(self):
            attempts.append(True)
            return None

        async def __aexit__(self, *exc):
            return False

    def _fake_async_playwright():
        return _FakeContext()

    api_mod = types.ModuleType("playwright.async_api")
    api_mod.async_playwright = _fake_async_playwright
    pw_mod = types.ModuleType("playwright")
    pw_mod.async_api = api_mod
    monkeypatch.setitem(sys.modules, "playwright", pw_mod)
    monkeypatch.setitem(sys.modules, "playwright.async_api", api_mod)
    return attempts


@respx.mock
async def test_search_bright_futures_uses_pubmed_not_dead_endpoint(tmp_path: Path):
    """The BF ?q= endpoint ignores the query and returns static nav HTML, so
    the direct bright-futures route goes straight to the PubMed
    organization=AAP search without touching the dead endpoint."""
    from unittest.mock import AsyncMock

    from scholar_mcp.medical.models import MedicalArticle
    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    route = respx.get(BF_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [
            MedicalArticle(
                title=(
                    "American Academy of Pediatrics guideline: "
                    "ibuprofen use in infants under 6 months"
                ),
                abstract=(
                    "Recommendations and best practice for ibuprofen dosing "
                    "and contraindications in children under 6 months."
                ),
                pmid="12345",
                year="2024",
            )
        ],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    try:
        guidelines, meta = await engine.search_bright_futures("ibuprofen children")
        assert len(guidelines) == 1
        assert guidelines[0].source == "pubmed-aap"
        assert meta.error is False
        assert route.call_count == 0
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_search_aap_policy_html(tmp_path: Path):
    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(
        html="""
    <html><body>
      <article class="publication-item">
        <h2><a href="/pediatrics/article/1">AAP Policy Statement on Asthma 2023</a></h2>
        <p>Policy summary.</p>
      </article>
    </body></html>
    """
    )

    guidelines, meta = await engine.search_aap_policy("asthma")
    assert len(guidelines) == 1
    assert guidelines[0].source == "aap-policy"
    assert guidelines[0].year == "2023"
    assert guidelines[0].category == "Policy Statement"
    await cache.close()
    await http_client.aclose()


@respx.mock
async def test_search_aap_policy_recovers_refused_page_through_impersonation(
    tmp_path: Path, identities
):
    """publications.aap.org refuses httpx; an impersonated Safari is served the page."""
    engine, cache, http_client = await _engine(tmp_path)
    engine.settings.enable_browser_fallback = False
    respx.get(AAP_URL).respond(status_code=403)
    identities(
        safari=httpx.Response(
            200,
            html="""
    <html><body>
      <article class="publication-item">
        <h2><a href="/pediatrics/article/1">AAP Policy Statement on Asthma 2023</a></h2>
        <p>Policy summary.</p>
      </article>
    </body></html>
    """,
        )
    )
    try:
        guidelines, meta = await engine.search_aap_policy("asthma")
        assert [g.title for g in guidelines] == ["AAP Policy Statement on Asthma 2023"]
        assert meta.error is False
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_search_aap_guidelines_combines_and_dedups(tmp_path: Path):
    """Combined search merges the PubMed-backed bright-futures route with the
    AAP scrape and dedups identical normalized titles."""
    from unittest.mock import AsyncMock

    from scholar_mcp.medical.models import MedicalArticle
    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    engine.settings.enable_browser_fallback = False
    respx.get(AAP_URL).respond(
        html="<div class='search-result'>"
        "<h3><a href='/a'>Guideline on Nutrition 2023</a></h3><p>Different text.</p>"
        "</div>"
    )

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [
            MedicalArticle(
                title="Guideline on Nutrition 2023",
                abstract="Nutrition guideline recommendations and best practice.",
                pmid="999",
                year="2023",
            )
        ],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    guidelines, meta = await engine.search_aap_guidelines("nutrition")
    assert len(guidelines) == 1  # exact normalized-title dedup
    await cache.close()
    await http_client.aclose()


def test_dedupe_guidelines_keeps_both_editions():
    """Two AAP items with one title a year apart or less are one guideline;
    the same title six years apart is a new edition and stays."""
    from scholar_mcp.medical.models import PediatricGuideline
    from scholar_mcp.medical.pediatrics import _dedupe_guidelines

    title = "Recommendations for Prevention and Control of Influenza in Children"

    def item(year: str) -> PediatricGuideline:
        return PediatricGuideline(
            title=title, organization="AAP", url="", source="aap-policy", year=year
        )

    assert [g.year for g in _dedupe_guidelines([item("2018"), item("2024")])] == [
        "2018", "2024",
    ]
    assert [g.year for g in _dedupe_guidelines([item("2023"), item("2024")])] == ["2023"]
    assert [g.year for g in _dedupe_guidelines([item(""), item("2024")])] == [""]


@respx.mock
async def test_search_aap_guidelines_pubmed_rows_take_category_from_title(tmp_path: Path):
    """PubMed-backed AAP rows were all labelled "Policy Statement". The
    category now comes from the title marker; a title without one gets none.
    Two copies of one guideline (title differing only by the "A Report of
    the ..." tail) merge."""
    from scholar_mcp.medical.models import MedicalArticle

    engine, cache, http_client = await _engine(tmp_path)
    engine.settings.enable_browser_fallback = False
    respx.get(AAP_URL).respond(status_code=403)
    core = "Evaluation and Management of Well-Appearing Febrile Infants 8 to 60 Days Old"
    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [
            MedicalArticle(
                title=f"Clinical Practice Guideline: {core}",
                journal="Pediatrics", abstract="Guideline recommendations.", pmid="1",
            ),
            MedicalArticle(
                title=f"Clinical Practice Guideline: {core}: A Report of the Subcommittee",
                journal="Pediatrics", abstract="Guideline recommendations.", pmid="2",
            ),
            MedicalArticle(
                title="Febrile Infants: Fever Without a Source Guideline",
                journal="Pediatrics", abstract="Guideline recommendations.", pmid="3",
            ),
        ],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed
    try:
        guidelines, _ = await engine.search_aap_guidelines("febrile infant")
        assert [(g.title, g.category) for g in guidelines] == [
            (f"Clinical Practice Guideline: {core}", "Clinical Practice Guideline"),
            ("Febrile Infants: Fever Without a Source Guideline", ""),
        ]
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_search_pediatric_literature_keeps_journal_filter_when_relaxing(tmp_path: Path):
    from scholar_mcp.medical.pubmed import MedicalPubMedClient

    engine, cache, http_client = await _engine(tmp_path)
    engine.pubmed = MedicalPubMedClient(
        http_client=http_client, cache=cache, settings=engine.settings
    )
    esearch = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    try:
        respx.get(esearch).respond(json={"esearchresult": {"idlist": []}})
        await engine.search_pediatric_literature(
            "Epstein-Barr virus infectious mononucleosis exudative tonsillitis "
            "posterior cervical lymphadenopathy rash adolescent",
            max_results=5,
        )
        terms = [
            c.request.url.params.get("term", "")
            for c in respx.calls
            if str(c.request.url).startswith(esearch)
        ]
        assert len(terms) == 4  # initial + 3 relaxed rungs
        assert all('"JAMA Pediatrics"[Journal]' in t for t in terms)
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_search_bright_futures_pubmed_failure_marks_error(tmp_path: Path):
    """PubMed transport failure on the bright-futures route reports error and
    caches nothing, so a retry hits the network again."""
    from unittest.mock import AsyncMock

    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    route = respx.get(BF_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.side_effect = RuntimeError("boom")
    engine.pubmed = mock_pubmed

    try:
        guidelines, meta = await engine.search_bright_futures("nutrition")
        assert guidelines == []
        assert meta.error is True
        assert route.call_count == 0
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_search_aap_policy_marks_error_on_failure(tmp_path: Path):
    engine, cache, http_client = await _engine(tmp_path)
    try:
        respx.get(AAP_URL).mock(side_effect=httpx.ConnectError("boom"))

        guidelines, meta = await engine.search_aap_policy("nutrition")
        assert guidelines == []
        assert meta.error is True
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_search_aap_guidelines_pubmed_results_clear_scrape_error(tmp_path: Path):
    """AAP scrape failing while the PubMed-backed bright-futures route yields
    results returns them clean: PubMed never touches the Cloudflare-walled
    AAP host, so the scrape error is stale, not an incomplete result."""
    from unittest.mock import AsyncMock

    from scholar_mcp.medical.models import MedicalArticle
    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    engine.settings.enable_browser_fallback = False
    respx.get(AAP_URL).mock(side_effect=httpx.ConnectError("boom"))

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [
            MedicalArticle(
                title=(
                    "American Academy of Pediatrics guideline: "
                    "infant nutrition recommendations"
                ),
                abstract=(
                    "Recommendations and best practice for complementary feeding."
                ),
                pmid="12345",
                year="2024",
            )
        ],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed
    try:
        guidelines, meta = await engine.search_aap_guidelines("nutrition")
        assert guidelines
        assert meta.error is False
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_search_bright_futures_pubmed_empty_returns_empty_no_error(tmp_path: Path):
    """Empty PubMed result on the bright-futures route is a genuine empty, not
    an error — nothing left to query."""
    from unittest.mock import AsyncMock

    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    route = respx.get(BF_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    try:
        guidelines, meta = await engine.search_bright_futures("nutrition")
        assert guidelines == []
        assert meta.error is False
        assert route.call_count == 0
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_direct_scrapes_drop_items_unrelated_to_query(tmp_path: Path):
    """server.py routes to search_aap_policy directly; that path must apply
    the query-overlap filter so SPA navigation junk cannot reach callers."""
    engine, cache, http_client = await _engine(tmp_path)
    junk_html = """
    <html><body>
      <div class="search-result">
        <h3 class="title"><a href="/practice-management/aap-policy/quality">Quality Improvement</a></h3>
        <p>Site navigation.</p>
      </div>
    </body></html>
    """
    respx.get(AAP_URL).respond(html=junk_html)

    aap, aap_meta = await engine.search_aap_policy("nutrition")
    assert aap == []
    assert aap_meta.error is False

    await cache.close()
    await http_client.aclose()


@respx.mock
async def test_search_aap_guidelines_falls_back_to_pubmed_on_scrape_failure(tmp_path: Path):
    """Both AAP scrapes failing (e.g. Cloudflare 403) falls back to a PubMed
    publication-type search filtered to AAP instead of returning nothing."""
    from unittest.mock import AsyncMock

    from scholar_mcp.medical.models import MedicalArticle
    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    engine.settings.enable_browser_fallback = False
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [
            MedicalArticle(
                title=(
                    "American Academy of Pediatrics guideline: "
                    "ibuprofen use in infants under 6 months"
                ),
                abstract=(
                    "Recommendations and best practice for ibuprofen dosing "
                    "and contraindications in children under 6 months."
                ),
                pmid="12345",
                year="2024",
            )
        ],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    guidelines, meta = await engine.search_aap_guidelines("ibuprofen children")
    assert len(guidelines) == 1
    assert guidelines[0].source == "pubmed-aap"
    assert guidelines[0].organization == "American Academy of Pediatrics"
    assert meta.error is False
    term = mock_pubmed.search_articles.await_args.args[0]
    assert "ibuprofen" in term
    await cache.close()
    await http_client.aclose()


@respx.mock
async def test_search_aap_guidelines_ignores_scrape_items_unrelated_to_query(tmp_path: Path):
    """The AAP search page is a SPA that renders static nav items regardless
    of the query. Items whose title shares no word with the query are junk
    and must not block the PubMed fallback."""
    from unittest.mock import AsyncMock

    from scholar_mcp.medical.models import MedicalArticle
    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    engine.settings.enable_browser_fallback = False
    respx.get(AAP_URL).respond(
        html="""
    <html><body>
      <div class="search-result">
        <h3 class="title"><a href="/practice-management/aap-policy/quality">Quality Improvement</a></h3>
        <p>Site navigation.</p>
      </div>
      <div class="search-result">
        <h3 class="title"><a href="/practice-management/aap-policy/stories">Implementation Stories</a></h3>
        <p>Site news.</p>
      </div>
    </body></html>
    """
    )

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [
            MedicalArticle(
                title=(
                    "American Academy of Pediatrics guideline: "
                    "ibuprofen use in infants under 6 months"
                ),
                abstract=(
                    "Recommendations and best practice for ibuprofen dosing "
                    "and contraindications in children under 6 months."
                ),
                pmid="12345",
                year="2024",
            )
        ],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    guidelines, meta = await engine.search_aap_guidelines("ibuprofen children")
    assert len(guidelines) == 1
    assert guidelines[0].source == "pubmed-aap"
    assert meta.error is False
    await cache.close()
    await http_client.aclose()


@respx.mock
async def test_search_aap_guidelines_browser_is_last_resort(tmp_path: Path, monkeypatch):
    """The camoufox browser fallback must run only after the PubMed fallback
    also found nothing."""
    import sys
    import types
    from unittest.mock import AsyncMock

    from scholar_mcp.medical.models import MedicalArticle
    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    rendered_html = """
    <html><body>
      <div class="search-result">
        <h3 class="title"><a href="/pediatrics/article/9">
          Ibuprofen Safety in Infants 2024</a></h3>
        <p class="description">Policy summary for infant dosing.</p>
      </div>
    </body></html>
    """

    attempts, _urls, _exits, _sleeps = _install_fake_camoufox(monkeypatch, rendered_html)
    # Block the legacy playwright path so the pre-camoufox source cannot open
    # a real browser during this test.
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen")
        assert attempts, "browser fallback never attempted"
        assert guidelines
        assert guidelines[0].title.startswith("Ibuprofen Safety")
        assert meta.error is False
    finally:
        await cache.close()
        await http_client.aclose()



@respx.mock
async def test_last_resort_browser_scrape_uses_camoufox_and_encodes_query(
    tmp_path: Path, monkeypatch
):
    """The last-resort browser scrape must drive camoufox (not playwright)
    and URL-encode the query it appends as ?q= so '&' or '#' in an
    agent-supplied query cannot misroute the request."""
    from unittest.mock import AsyncMock

    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    camoufox_attempts, captured, _exits, _sleeps = _install_fake_camoufox(monkeypatch)
    pw_attempts = _install_fake_playwright(monkeypatch)

    try:
        await engine.search_aap_guidelines("ibuprofen & children")
        assert captured, "browser fallback never attempted"
        assert "ibuprofen+%26+children" in captured[0]
        assert not pw_attempts, "playwright path still reachable"
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_browser_fallback_skipped_when_pubmed_yields_results(tmp_path: Path, monkeypatch):
    """The camoufox browser must never launch when the PubMed fallback
    already returned results."""
    from unittest.mock import AsyncMock

    from scholar_mcp.medical.models import MedicalArticle
    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [
            MedicalArticle(
                title=(
                    "American Academy of Pediatrics guideline: "
                    "ibuprofen use in infants under 6 months"
                ),
                abstract=(
                    "Recommendations and best practice for ibuprofen dosing "
                    "and contraindications in children under 6 months."
                ),
                pmid="12345",
                year="2024",
            )
        ],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    camoufox_attempts, _urls, _exits, _sleeps = _install_fake_camoufox(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen children")
        assert not camoufox_attempts, "browser launched despite PubMed results"
        assert len(guidelines) == 1
        assert guidelines[0].source == "pubmed-aap"
        assert meta.error is False
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_parse_new_search_results_markup(tmp_path: Path, monkeypatch):
    """AAP moved search to /pediatrics/search-results (Solr). Result items
    are div.item-container with the title in h4 > a under .sri-title; the old
    /pediatrics/search endpoint 404s. The parser must extract these items."""
    from unittest.mock import AsyncMock

    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    rendered_html = """
    <html><body>
      <div class="sr-list al-article-box al-normal">
        <div class="item-container">
          <div class="item-info">
            <div class="sri-title customLink al-title">
              <h4><a href="/pediatrics/article/155/2/e2024068415/200612/There-Are-No-Bad-Kids?searchresult=1">
                There Are No Bad Kids: An Antiracist Approach to
                <strong>Oppositional</strong> <strong>Defiant</strong> Disorder 2024</a></h4>
            </div>
            <div class="badge-bar"><div class="resource-links-info">
              <div class="item"><a href="/pediatrics/article-pdf/1756741/peds.2024-068415.pdf">PDF</a></div>
            </div></div>
          </div>
        </div>
      </div>
    </body></html>
    """

    _install_fake_camoufox(monkeypatch, rendered_html)
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("oppositional defiant")
        assert guidelines, "new search-results markup not parsed"
        g = guidelines[0]
        assert "Oppositional Defiant Disorder" in g.title, (
            "nested highlight nodes must be space-separated, not concatenated"
        )
        assert "/pediatrics/article/" in g.url
        assert "article-pdf" not in g.url, "link must be the article, not the PDF badge"
        assert meta.error is False
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_camoufox_scrape_renavigates_when_challenge_redirects(
    tmp_path: Path, monkeypatch
):
    """The Cloudflare interstitial redirects to a mangled URL
    (?autologincheck=redirected appended to the query) that 404s. Once the
    challenge clears, the scrape must re-navigate to the clean target URL
    before grabbing content."""
    from unittest.mock import AsyncMock

    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    rendered_html = """
    <html><body>
      <div class="item-container">
        <div class="item-info">
          <div class="sri-title al-title">
            <h4><a href="/pediatrics/article/9">Ibuprofen Safety in Infants 2024</a></h4>
          </div>
        </div>
      </div>
    </body></html>
    """
    mangled = (
        f"{AAP_URL}?q=ibuprofen?autologincheck=redirected"
    )
    challenge_html = (
        "<html><head><title>Just a moment...</title></head>"
        "<body><div id='challenge-platform'></div></body></html>"
    )
    _attempts, captured, _exits, sleeps = _install_fake_camoufox(
        monkeypatch,
        rendered_html,
        first_landing_url=mangled,
        challenge_html=challenge_html,
    )
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen")
        assert len(captured) >= 2, (
            "no re-navigation after the challenge mangled the first landing"
        )
        assert captured[-1] == f"{AAP_URL}?q=ibuprofen"
        assert guidelines, "content was read before re-navigation: got the challenge page"
        assert "Ibuprofen Safety in Infants" in guidelines[0].title
        assert meta.error is False
        # The mangled URL means the challenge already cleared: the poll ends at
        # once even though this landing still serves challenge markers.
        assert sleeps == []
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_camoufox_tolerates_aborted_goto_during_challenge(
    tmp_path: Path, monkeypatch
):
    """The Cloudflare interstitial navigates the page itself; when that
    redirect races the in-flight goto, Playwright raises NS_BINDING_ABORTED.
    The abort means the challenge is in progress, not that navigation
    failed: the scrape must continue into the settle/re-navigate recovery
    instead of giving up."""
    from unittest.mock import AsyncMock

    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    rendered_html = """
    <html><body>
      <div class="item-container"><div class="sri-title">
        <h4><a href="/pediatrics/article/9">Ibuprofen Safety in Infants 2024</a></h4>
      </div></div>
    </body></html>
    """
    challenge_html = (
        "<html><head><title>Just a moment...</title></head>"
        "<body><div id='challenge-platform'></div></body></html>"
    )
    _attempts, captured, _exits, _sleeps = _install_fake_camoufox(
        monkeypatch,
        rendered_html,
        challenge_html=challenge_html,
        abort_first_goto=True,
    )
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen")
        assert len(captured) >= 2, "aborted first goto was not followed by a re-navigation"
        assert guidelines, "aborted goto aborted the whole scrape"
        assert "Ibuprofen Safety in Infants" in guidelines[0].title
        assert meta.error is False
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_camoufox_keeps_first_pass_when_renavigation_is_empty(
    tmp_path: Path, monkeypatch
):
    """A re-navigation that lands on another challenge must not discard results
    the first pass already parsed."""
    from unittest.mock import AsyncMock

    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    # First pass has real results but a mangled landing URL, so the code
    # re-navigates; the second pass comes back as a bare challenge page.
    good_html = """
    <html><body>
      <div class="item-container"><div class="sri-title">
        <h4><a href="/pediatrics/article/9">Ibuprofen Safety in Infants 2024</a></h4>
      </div></div>
    </body></html>
    """
    challenge_html = (
        "<html><head><title>Just a moment...</title></head><body></body></html>"
    )

    # rendered_html is what nav>=2 serves; challenge_html is nav 1. Swap them so
    # nav 1 is good and nav 2 is the challenge.
    _attempts, captured, _exits, _sleeps = _install_fake_camoufox(
        monkeypatch,
        rendered_html=challenge_html,
        first_landing_url=f"{AAP_URL}?q=ibuprofen?autologincheck=redirected",
        challenge_html=good_html,
    )
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen")
        assert len(captured) >= 2, "expected a re-navigation attempt"
        assert guidelines, "first-pass results were discarded by the empty retry"
        assert "Ibuprofen Safety in Infants" in guidelines[0].title
        assert meta.error is False
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_camoufox_scrape_is_time_bounded(tmp_path: Path, monkeypatch):
    """The browser fallback must not run unbounded: a hung navigation is cut
    off by a total timeout and the browser context is still torn down."""
    from unittest.mock import AsyncMock

    from scholar_mcp.medical import pediatrics as pediatrics_mod
    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    monkeypatch.setattr(pediatrics_mod, "_CAMOUFOX_TOTAL_TIMEOUT_S", 0.05)
    _attempts, _captured, exits, _sleeps = _install_fake_camoufox(
        monkeypatch, rendered_html="<html></html>", hang_s=5.0
    )
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen")
        assert guidelines == []
        assert meta.error is True
        assert exits, "browser context was not torn down after the timeout"
    finally:
        await cache.close()
        await http_client.aclose()


def test_title_selection_prefers_article_heading_over_section_heading():
    """select_one with a comma list matches in document order, not selector
    order: an h2 before the h4 must not win the title."""
    from scholar_mcp.medical.pediatrics import PediatricsEngine

    html = """
    <html><body><div class="item-container">
      <h2>Search Results For Your Query</h2>
      <div class="sri-title">
        <h4><a href="/pediatrics/article/9">Ibuprofen Safety in Infants 2024</a></h4>
      </div>
    </div></body></html>
    """
    items = PediatricsEngine._parse_guideline_items(
        None, html, ".item-container", "https://publications.aap.org",
        "aap-policy",
    )
    assert items
    assert items[0].title == "Ibuprofen Safety in Infants 2024"
    assert items[0].url.endswith("/pediatrics/article/9")


@respx.mock
async def test_camoufox_waits_on_results_not_the_clock(tmp_path: Path, monkeypatch):
    """When result items are already rendered on the first navigation, the
    scrape returns them without spending any wait budget."""
    from unittest.mock import AsyncMock

    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    rendered_html = """
    <html><body><div class="item-container"><div class="sri-title">
      <h4><a href="/pediatrics/article/9">Ibuprofen Safety in Infants 2024</a></h4>
    </div></div></body></html>
    """
    _attempts, _captured, _exits, sleeps = _install_fake_camoufox(
        monkeypatch, rendered_html
    )
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen")
        assert guidelines, "rendered results were not parsed"
        assert "Ibuprofen Safety in Infants" in guidelines[0].title
        assert meta.error is False
        assert sleeps == [], f"fixed sleeps burned on the happy path: {sleeps}"
    finally:
        await cache.close()
        await http_client.aclose()


import pytest


@pytest.mark.parametrize(
    "challenge_html",
    [
        # Localised title, but the body still carries the platform markers.
        "<html><head><title>Un momento...</title></head>"
        "<body><div id='challenge-platform'></div></body></html>",
        "<html><head><title>Einen Moment bitte...</title></head>"
        "<body><div class='cf-browser-verification'></div></body></html>",
    ],
)
@respx.mock
async def test_camoufox_detects_localized_challenge(
    tmp_path: Path, monkeypatch, challenge_html
):
    """A challenge page whose title is localised must still trigger
    re-navigation; detection keys off the platform markers, not the English
    title text."""
    from unittest.mock import AsyncMock

    from scholar_mcp.utils.sqlite_cache import CacheMetadata

    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)

    mock_pubmed = AsyncMock()
    mock_pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    engine.pubmed = mock_pubmed

    rendered_html = """
    <html><body><div class="item-container"><div class="sri-title">
      <h4><a href="/pediatrics/article/9">Ibuprofen Safety in Infants 2024</a></h4>
    </div></div></body></html>
    """
    # Clean first landing URL, but the served page is still the challenge:
    # only the content check can catch this.
    _attempts, captured, _exits, _sleeps = _install_fake_camoufox(
        monkeypatch,
        rendered_html,
        challenge_html=challenge_html,
    )
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen")
        assert len(captured) >= 2, "localized challenge did not trigger re-navigation"
        assert guidelines, "results on the second navigation were not returned"
        assert "Ibuprofen Safety in Infants" in guidelines[0].title
        assert meta.error is False
    finally:
        await cache.close()
        await http_client.aclose()


def test_anchor_without_href_falls_back_to_item_link():
    """A title anchor carrying only a name attribute must not short-circuit
    the URL to base_url; the first href-bearing anchor in the item wins."""
    from scholar_mcp.medical.pediatrics import PediatricsEngine

    html = """
    <html><body><div class="item-container"><div class="sri-title">
      <h4><a name="anchor">Ibuprofen Safety in Infants 2024</a></h4>
      <a href="/pediatrics/article/9">Read more</a>
    </div></div></body></html>
    """
    items = PediatricsEngine._parse_guideline_items(
        None, html, ".item-container", "https://publications.aap.org",
        "aap-policy",
    )
    assert items
    assert items[0].url.endswith("/pediatrics/article/9")


def test_title_highlight_inside_word_not_split():
    """Solr highlights a partial token mid-word (<strong>Oppo</strong>sitional);
    the separator must not inject a space there."""
    from scholar_mcp.medical.pediatrics import PediatricsEngine

    html = """
    <html><body><div class="item-container"><div class="sri-title">
      <h4><a href="/pediatrics/article/9"><strong>Oppo</strong>sitional
      Defiant Disorder 2024</a></h4>
    </div></div></body></html>
    """
    items = PediatricsEngine._parse_guideline_items(
        None, html, ".item-container", "https://publications.aap.org",
        "aap-policy",
    )
    assert items
    assert items[0].title == "Oppositional Defiant Disorder 2024"


async def test_filter_matches_drops_stopword_only_overlap(tmp_path):
    engine, cache, http_client = await _engine(tmp_path)
    try:
        # Every shared token ("of", "in", "children") is a stopword: the old
        # 1-token-OR rule kept this navigation junk.
        junk = [PediatricGuideline(
            title="Care of Children in Practice Settings",
            organization="AAP", url="https://x", source="aap-policy",
        )]
        kept = engine._filter_matches(junk, "management of otitis media in children")
        assert kept == []
    finally:
        await cache.close()
        await http_client.aclose()


async def test_filter_matches_keeps_rare_single_token_title(tmp_path):
    engine, cache, http_client = await _engine(tmp_path)
    try:
        # "tubes" is the only substantive overlap, but it is rare and
        # discriminating: dropping it loses the right guideline entirely.
        keep = [PediatricGuideline(
            title="Tympanostomy Tubes",
            organization="AAP", url="https://x", source="aap-policy",
        )]
        kept = engine._filter_matches(keep, "ear tubes in children")
        assert [g.title for g in kept] == ["Tympanostomy Tubes"]
    finally:
        await cache.close()
        await http_client.aclose()


async def test_pubmed_tier_reuses_unfiltered_bright_futures_results(tmp_path, monkeypatch):
    # AAP scrape returns only stopword junk; BF (PubMed) returns a guideline
    # titled "Acute Otitis Media" for query "ear infection in children".
    # The result must surface despite zero token overlap (the PubMed tier is
    # not token-filtered), and _pubmed_guidelines must be called exactly once
    # (by search_bright_futures; the old re-call is gone).
    engine, cache, http_client = await _engine(tmp_path)
    try:
        real = PediatricGuideline(
            title="Acute Otitis Media", organization="American Academy of Pediatrics",
            url="https://pubmed.ncbi.nlm.nih.gov/1/", source="pubmed-aap",
        )
        calls = 0

        async def fake_pubmed(query):
            nonlocal calls
            calls += 1
            return [real]

        monkeypatch.setattr(engine, "_pubmed_guidelines", fake_pubmed)
        monkeypatch.setattr(
            engine,
            "search_aap_policy",
            AsyncMock(return_value=([PediatricGuideline(
                title="Care of Children in Practice Settings",
                organization="AAP", url="https://x", source="aap-policy",
            )], CacheMetadata(cached=False, cache_age=0, error=False))),
        )
        results, meta = await engine.search_aap_guidelines("ear infection in children")
        assert [g.title for g in results] == ["Acute Otitis Media"]
        assert meta.error is False
        assert calls == 1
    finally:
        await cache.close()
        await http_client.aclose()


async def test_cache_if_any_parity(tmp_path: Path):
    """The shared no-empty-cache guard caches a non-empty list under the given
    source and writes nothing for an empty one."""
    from scholar_mcp.medical.pediatrics import _cache_if_any

    engine, cache, http_client = await _engine(tmp_path)
    try:
        item = PediatricGuideline(title="G", url="u", organization="AAP", source="aap-policy")
        await _cache_if_any(cache, "k:hit", [item], "bright_futures")
        cached, meta = await cache.get("k:hit")
        assert meta.cached
        assert cached == [item.to_dict()]

        await _cache_if_any(cache, "k:empty", [], "bright_futures")
        cached, meta = await cache.get("k:empty")
        assert not meta.cached
        assert cached is None
    finally:
        await cache.close()
        await http_client.aclose()

_RESULTS_HTML = """
<html><body><div class="item-container"><div class="sri-title">
  <h4><a href="/pediatrics/article/9">Ibuprofen Safety in Infants 2024</a></h4>
</div></div></body></html>
"""
_CHALLENGE_HTML = (
    "<html><head><title>Just a moment...</title></head>"
    "<body><div id='challenge-platform'></div></body></html>"
)
_MID_REDIRECT = (
    "Page.content: Unable to retrieve content because the page is navigating "
    "and changing the content."
)


class _ScriptedPage:
    """AAP results page whose content() the test scripts read by read.

    ``reads`` replays one entry per content() call: an Exception is raised, a
    string returned, and the last entry repeats. ``after_selector`` swaps in a
    new script once wait_for_selector has run, like a list that renders after
    DOMContentLoaded. ``landings`` gives the URL each goto lands on (None: the
    requested URL).
    """

    def __init__(self, reads, after_selector=None, landings=()):
        self._reads = list(reads)
        self._after_selector = after_selector
        self._landings = list(landings)
        self.url = ""
        self.gotos: list[str] = []
        self.sleeps: list[int] = []

    async def goto(self, url, *a, **k):
        index = len(self.gotos)
        landed = self._landings[index] if index < len(self._landings) else None
        self.gotos.append(url)
        self.url = landed or url

    async def content(self):
        entry = self._reads.pop(0) if len(self._reads) > 1 else self._reads[0]
        if isinstance(entry, Exception):
            raise entry
        return entry

    async def wait_for_selector(self, selector, timeout=None):
        if self._after_selector is None:
            raise TimeoutError(f"no element matching {selector}")
        self._reads = list(self._after_selector)

    async def wait_for_timeout(self, ms):
        self.sleeps.append(ms)


async def _aap_engine(tmp_path: Path):
    """Engine whose plain-HTTP AAP scrape is refused (403) and whose PubMed
    fallback is empty, so the camoufox scrape is the only source of results."""
    engine, cache, http_client = await _engine(tmp_path)
    respx.get(AAP_URL).respond(status_code=403)
    engine.pubmed = AsyncMock()
    engine.pubmed.search_articles.return_value = (
        [],
        CacheMetadata(cached=False, cache_age=0),
    )
    return engine, cache, http_client


@respx.mock
async def test_camoufox_waits_for_items_that_render_after_domcontentloaded(
    tmp_path: Path, monkeypatch
):
    """A challenge-free page can hand back its shell at DOMContentLoaded and
    render the list afterwards: the first pass must wait for the items instead
    of returning the empty shell."""
    engine, cache, http_client = await _aap_engine(tmp_path)
    page = _ScriptedPage(
        ["<html><body><div id='app'></div></body></html>"],
        after_selector=[_RESULTS_HTML],
    )
    _install_fake_camoufox(monkeypatch, page_factory=lambda: page)
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen")
        assert guidelines, "the empty shell was returned before the list rendered"
        assert "Ibuprofen Safety in Infants" in guidelines[0].title
        assert meta.error is False
        assert page.gotos == [f"{AAP_URL}?q=ibuprofen"], "no re-navigation expected"
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_camoufox_polls_until_the_challenge_clears(tmp_path: Path, monkeypatch):
    """Reads that raise mid-redirect or still show the interstitial are polled
    through; a page that is real and still on the target URL needs no
    re-navigation."""
    engine, cache, http_client = await _aap_engine(tmp_path)
    page = _ScriptedPage([RuntimeError(_MID_REDIRECT), _CHALLENGE_HTML, _RESULTS_HTML])
    _install_fake_camoufox(monkeypatch, page_factory=lambda: page)
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen")
        assert guidelines, "gave up before the challenge cleared"
        assert "Ibuprofen Safety in Infants" in guidelines[0].title
        assert meta.error is False
        assert page.gotos == [f"{AAP_URL}?q=ibuprofen"], "no re-navigation expected"
        assert page.sleeps == [500, 500]
    finally:
        await cache.close()
        await http_client.aclose()


@respx.mock
async def test_camoufox_keeps_first_pass_when_the_page_dies_after_renavigation(
    tmp_path: Path, monkeypatch
):
    """The first pass already parsed results; a content() fault after the
    re-navigation must not discard them."""
    engine, cache, http_client = await _aap_engine(tmp_path)
    mangled = f"{AAP_URL}?q=ibuprofen?autologincheck=redirected"
    page = _ScriptedPage(
        [_RESULTS_HTML, RuntimeError("Target page, context or browser has been closed")],
        landings=[mangled],
    )
    _install_fake_camoufox(monkeypatch, page_factory=lambda: page)
    _install_fake_playwright(monkeypatch)

    try:
        guidelines, meta = await engine.search_aap_guidelines("ibuprofen")
        assert len(page.gotos) == 2, "expected a re-navigation attempt"
        assert guidelines, "first-pass results were discarded by the failed re-read"
        assert "Ibuprofen Safety in Infants" in guidelines[0].title
        assert meta.error is False
    finally:
        await cache.close()
        await http_client.aclose()
