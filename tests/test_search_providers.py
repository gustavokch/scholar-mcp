import asyncio
import logging
import time
from typing import NamedTuple

import httpx
import pytest
import respx

from scholar_mcp.config import Settings
from scholar_mcp.models import IdentifierMap, PaperMetadata
from scholar_mcp.providers.crossref import CrossRefProvider
from scholar_mcp.providers.europe_pmc import annotate_oa_status
from scholar_mcp.providers.mirrors import MirrorProvider, _extract_pdf_url
from scholar_mcp.providers.pubmed import PubMedProvider
from scholar_mcp.utils.http import AsyncHttpClient

ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
CROSSREF = "https://api.crossref.org/works"
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
EPMC_LOGGER = "scholar_mcp.providers.europe_pmc"


@pytest.fixture
async def client():
    c = AsyncHttpClient(settings=Settings(), max_retries=1, backoff_base=0.01)
    yield c
    await c.aclose()


def _pubmed_article(
    pmid: str,
    title: str = "A PubMed Paper.",
    abstract: str = "",
    journal: str = "Nature",
    year: str = "2020",
    issn: str = "",
    pubtypes: tuple[str, ...] = ("Journal Article",),
    doi: str = "",
) -> str:
    """One EFetch PubmedArticle.

    DateCompleted precedes PubDate on purpose: a parser that takes the first
    <Year> in the record reads the indexing year, not the publication year.
    """
    abstract_xml = (
        f"<Abstract><AbstractText>{abstract}</AbstractText></Abstract>" if abstract else ""
    )
    issn_xml = f'<ISSN IssnType="Print">{issn}</ISSN>' if issn else ""
    types = "".join(f"<PublicationType>{t}</PublicationType>" for t in pubtypes)
    doi_xml = f'<ArticleId IdType="doi">{doi}</ArticleId>' if doi else ""
    return f"""
  <PubmedArticle>
    <MedlineCitation>
      <PMID>{pmid}</PMID>
      <DateCompleted><Year>2001</Year></DateCompleted>
      <Article>
        <Journal>{issn_xml}<JournalIssue><PubDate><Year>{year}</Year></PubDate></JournalIssue>
          <Title>{journal}</Title></Journal>
        <ArticleTitle>{title}</ArticleTitle>
        {abstract_xml}
        <AuthorList><Author><LastName>Doudna</LastName><ForeName>Jennifer</ForeName></Author></AuthorList>
        <PublicationTypeList>{types}</PublicationTypeList>
      </Article>
    </MedlineCitation>
    <PubmedData><ArticleIdList><ArticleId IdType="pubmed">{pmid}</ArticleId>{doi_xml}</ArticleIdList></PubmedData>
  </PubmedArticle>"""


# NCBI Bookshelf chapter (StatPearls): Book lists editors before the chapter's
# authors, and the record has no Journal.
_STATPEARLS_RECORD = """
  <PubmedBookArticle>
    <BookDocument>
      <PMID Version="1">28613625</PMID>
      <ArticleIdList><ArticleId IdType="bookaccession">NBK430732</ArticleId></ArticleIdList>
      <Book>
        <Publisher><PublisherName>StatPearls Publishing</PublisherName></Publisher>
        <BookTitle book="statpearls">StatPearls</BookTitle>
        <PubDate><Year>2025</Year><Month>01</Month></PubDate>
        <AuthorList Type="editors"><Author><LastName>Editor</LastName><ForeName>Ed</ForeName></Author></AuthorList>
      </Book>
      <ArticleTitle book="statpearls" part="article-20379">Dengue Fever</ArticleTitle>
      <AuthorList Type="authors"><Author><LastName>Schaefer</LastName><ForeName>Thomas J</ForeName></Author></AuthorList>
      <PublicationType UI="D016454">Review</PublicationType>
      <Abstract><AbstractText>Dengue is a mosquito-borne viral infection.</AbstractText></Abstract>
    </BookDocument>
    <PubmedBookData><ArticleIdList><ArticleId IdType="pubmed">28613625</ArticleId></ArticleIdList></PubmedBookData>
  </PubmedBookArticle>"""


def _efetch_set(*records: str) -> str:
    return f'<?xml version="1.0"?><PubmedArticleSet>{"".join(records)}</PubmedArticleSet>'


def test_pubmed_query_builder_applies_filters():
    q = PubMedProvider.build_query(
        "crispr", author="Doudna J", journal="Nature", year_start=2015, year_end=2020
    )
    assert "crispr" in q
    assert '"Doudna J"[Author]' in q
    assert '"Nature"[Journal]' in q
    assert "2015" in q and "2020" in q and "[PDAT]" in q


@respx.mock
async def test_pubmed_search_surfaces_relaxed_variant(client):
    """finding 3: relax=True defaults on the scholar path with no metadata
    channel, so a relaxed answer is indistinguishable from an exact one.
    The full query returns no hits; a relaxed variant does; the caller must
    be able to see which variant actually answered.
    """
    respx.get(url__startswith=ESEARCH).mock(
        side_effect=[
            httpx.Response(200, json={"esearchresult": {"idlist": []}}),
            httpx.Response(200, json={"esearchresult": {"idlist": ["32000000"]}}),
        ]
    )
    _mock_efetch(_efetch_set(_pubmed_article("32000000", title="A Relaxed Paper")))
    provider = PubMedProvider(client, Settings())
    results = await provider.search(
        "novel therapeutic approaches for treating diabetes mellitus type",
        num_results=5,
    )
    assert len(results) == 1
    assert provider.last_relaxed_query is not None
    assert provider.last_relaxed_query != "novel therapeutic approaches for treating diabetes mellitus type"


@respx.mock
async def test_pubmed_search_returns_abstract_and_metadata(client):
    """ESummary carries no abstract: every scholar-path PubMed hit used to be
    scored on its title alone and reached the agent with an empty snippet."""
    esearch_route = respx.get(url__startswith=ESEARCH).mock(
        return_value=httpx.Response(200, json={"esearchresult": {"idlist": ["32000000"]}})
    )
    _mock_efetch(
        _efetch_set(
            _pubmed_article("32000000", abstract="Cas9 edits genomes.", doi="10.1038/nature123")
        )
    )
    results = await PubMedProvider(client, Settings()).search("crispr", num_results=5, sort="relevance")
    assert len(results) == 1
    paper = results[0]
    assert paper.abstract == "Cas9 edits genomes."
    assert paper.title == "A PubMed Paper"
    assert paper.pmid == "32000000"
    assert paper.doi == "10.1038/nature123"
    assert paper.year == "2020"  # PubDate, not DateCompleted
    assert paper.venue == "Nature"
    assert paper.source == "pubmed"
    # NCBI's default esearch order is date, not relevance.
    assert esearch_route.calls.last.request.url.params.get("sort") == "relevance"


@respx.mock
async def test_pubmed_search_sort_date(client):
    esearch_route = respx.get(url__startswith=ESEARCH).mock(
        return_value=httpx.Response(200, json={"esearchresult": {"idlist": ["32000000"]}})
    )
    _mock_efetch(_efetch_set(_pubmed_article("32000000")))
    results = await PubMedProvider(client, Settings()).search("crispr", num_results=5, sort="pub_date")
    assert len(results) == 1
    request = esearch_route.calls.last.request
    assert request.url.params.get("sort") == "pub_date"


@respx.mock
async def test_pubmed_search_captures_pubtype_and_issn(client):
    respx.get(url__startswith=ESEARCH).mock(
        return_value=httpx.Response(200, json={"esearchresult": {"idlist": ["111"]}})
    )
    _mock_efetch(
        _efetch_set(
            _pubmed_article(
                "111",
                title="A Randomized Trial of X.",
                journal="New England Journal of Medicine",
                year="2024",
                issn="0028-4793",
                pubtypes=("Journal Article", "Randomized Controlled Trial"),
            )
        )
    )
    results = await PubMedProvider(client, Settings()).search("x trial", num_results=5)
    assert len(results) == 1
    assert results[0].study_type == "Journal Article; Randomized Controlled Trial"
    assert results[0].evidence_grade == "1b"
    assert results[0].issn == "0028-4793"


@respx.mock
async def test_crossref_search_returns_metadata(client):
    route = respx.get(url__startswith=CROSSREF).mock(
        return_value=httpx.Response(
            200,
            json={
                "message": {
                    "items": [
                        {
                            "DOI": "10.1038/xref1",
                            "type": "journal-article",
                            "title": ["A CrossRef Paper"],
                            "author": [{"given": "Ada", "family": "Lovelace"}],
                            "container-title": ["Science"],
                            "issued": {"date-parts": [[2019]]},
                        }
                    ]
                }
            },
        )
    )
    results = await CrossRefProvider(client).search("crispr", num_results=5)
    assert results[0].doi == "10.1038/xref1"
    assert "Ada Lovelace" in results[0].authors
    # finding 5: a direct CrossRef search is not the resolver's top-up, and
    # must not carry the top-up's journal-article-only constraint -- a
    # preprint or proceedings paper is a legitimate result here.
    assert "type:journal-article" not in route.calls.last.request.url.params.get("filter", "")
    assert results[0].doc_type == "journal-article"
    assert results[0].source == "crossref"
    assert results[0].to_dict()["source"] == "crossref"


@respx.mock
async def test_crossref_search_journal_articles_only_sends_type_filter(client):
    route = respx.get(url__startswith=CROSSREF).mock(
        return_value=httpx.Response(200, json={"message": {"items": []}})
    )
    await CrossRefProvider(client).search(
        "crispr", num_results=5, journal_articles_only=True
    )
    assert "type:journal-article" in route.calls.last.request.url.params.get("filter", "")


@respx.mock
async def test_oa_status_annotated_in_one_batched_call(client):
    """oa_status must cost one request for the whole page, not one per paper."""
    route = respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {"doi": "10.1/a", "isOpenAccess": "Y"},
                        {"doi": "10.1/b", "isOpenAccess": "N"},
                    ]
                }
            },
        )
    )
    papers = [
        PaperMetadata(title="A", doi="10.1/a"),
        PaperMetadata(title="B", doi="10.1/b"),
        PaperMetadata(title="C", doi=None),
    ]
    await annotate_oa_status(papers, client)
    assert route.call_count == 1
    assert papers[0].oa_status == "oa"
    assert papers[1].oa_status == "closed"
    assert papers[2].oa_status == "unknown"


@respx.mock
async def test_oa_status_skip_logs_info_on_server_error(client, caplog):
    """A failed batch must leave an attributable trail for oa_status='unknown'."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(500, text="Server Error")
    )
    papers = [
        PaperMetadata(title="A", doi="10.1/a"),
        PaperMetadata(title="B", doi="10.1/b"),
    ]
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "unknown"
    assert papers[1].oa_status == "unknown"
    records = [
        r for r in caplog.records
        if r.name == EPMC_LOGGER and r.levelname == "INFO"
    ]
    assert len(records) == 1
    assert "2 papers" in records[0].getMessage()


@respx.mock
async def test_oa_status_skip_logs_info_on_malformed_json(client, caplog):
    """A 200 whose body is not JSON is still a skipped annotation, and must say so."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(200, text="not json at all")
    )
    papers = [PaperMetadata(title="A", doi="10.1/a")]
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "unknown"
    records = [
        r for r in caplog.records
        if r.name == EPMC_LOGGER and r.levelname == "INFO"
    ]
    assert len(records) == 1
    assert "1 paper" in records[0].getMessage()
    assert "1 papers" not in records[0].getMessage()


@respx.mock
async def test_oa_status_success_logs_nothing(client, caplog):
    """A successful batch (even with zero matching results) is not a skip."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(200, json={"resultList": {"result": []}})
    )
    papers = [PaperMetadata(title="A", doi="10.1/a")]
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    records = [r for r in caplog.records if r.name == EPMC_LOGGER]
    assert records == []


@respx.mock
async def test_oa_status_skip_count_excludes_already_annotated(client, caplog):
    """If the payload breaks mid-loop, the skip count must not re-count annotated papers."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {"doi": "10.1/a", "isOpenAccess": "Y"},
                        "garbage-row",  # .get() raises AttributeError mid-loop
                    ]
                }
            },
        )
    )
    papers = [
        PaperMetadata(title="A", doi="10.1/a"),
        PaperMetadata(title="B", doi="10.1/b"),
    ]
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "oa"  # annotated before the exception
    assert papers[1].oa_status == "unknown"
    records = [
        r for r in caplog.records
        if r.name == EPMC_LOGGER and r.levelname == "INFO"
    ]
    assert len(records) == 1
    assert "1 paper" in records[0].getMessage()
    assert "1 papers" not in records[0].getMessage()


@respx.mock
async def test_oa_status_empty_papers_logs_nothing(client, caplog):
    """An empty paper list returns before any request and must stay silent."""
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status([], client)
    records = [r for r in caplog.records if r.name == EPMC_LOGGER]
    assert records == []


@respx.mock
async def test_oa_status_no_identifiers_logs_nothing(client, caplog):
    """Papers with no DOI/PMID never reach Europe PMC and must stay silent."""
    papers = [PaperMetadata(title="A"), PaperMetadata(title="B")]
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "unknown"
    assert papers[1].oa_status == "unknown"
    records = [r for r in caplog.records if r.name == EPMC_LOGGER]
    assert records == []


@respx.mock
async def test_oa_status_duplicate_doi_annotates_both_papers(client):
    """Two papers sharing a DOI must both be annotated; the first must not be
    silently dropped by the identifier map."""
    route = respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {"doi": "10.1/a", "isOpenAccess": "Y", "pmcid": "PMC1"},
                    ]
                }
            },
        )
    )
    papers = [
        PaperMetadata(title="A1", doi="10.1/a"),
        PaperMetadata(title="A2", doi="10.1/A"),  # case-variant of the same DOI
    ]
    await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "oa"
    assert papers[1].oa_status == "oa"
    assert papers[0].pmcid == "PMC1"
    assert papers[1].pmcid == "PMC1"
    # A duplicated identifier must not bloat the query with a second clause.
    assert route.calls.last.request.url.params["query"].count("DOI:") == 1


@respx.mock
async def test_oa_status_duplicate_pmid_annotates_both_papers(client):
    """The pmid_map has the same overwrite flaw as doi_map; both papers must
    be annotated."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {"pmid": "123", "isOpenAccess": "N"},
                    ]
                }
            },
        )
    )
    papers = [
        PaperMetadata(title="P1", pmid="123"),
        PaperMetadata(title="P2", pmid="123"),
    ]
    await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "closed"
    assert papers[1].oa_status == "closed"


@respx.mock
async def test_oa_status_duplicate_doi_skip_log_counts_papers(client, caplog):
    """On server error the skip log must count papers, not unique identifiers:
    two papers sharing one DOI are 2 skipped papers."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(500, text="Server Error")
    )
    papers = [
        PaperMetadata(title="A1", doi="10.1/a"),
        PaperMetadata(title="A2", doi="10.1/a"),
    ]
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    records = [
        r for r in caplog.records
        if r.name == EPMC_LOGGER and r.levelname == "INFO"
    ]
    assert len(records) == 1
    assert "2 papers" in records[0].getMessage()


@respx.mock
async def test_oa_status_skip_count_ignores_duplicate_result_rows(client, caplog):
    """The exception-path count must count papers once each, even when Europe
    PMC returns the same identifier in two rows. Two rows for 10.1/a would
    inflate `annotated` to 2 while only paper A was hit, so paper B — which was
    never annotated — reported as '0 papers'."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {"doi": "10.1/a", "isOpenAccess": "Y"},
                        {"doi": "10.1/a", "isOpenAccess": "Y"},  # duplicate row
                        "garbage-row",  # .get() raises AttributeError mid-loop
                    ]
                }
            },
        )
    )
    papers = [
        PaperMetadata(title="A", doi="10.1/a"),
        PaperMetadata(title="B", doi="10.1/b"),
    ]
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "oa"
    assert papers[1].oa_status == "unknown"
    records = [
        r for r in caplog.records
        if r.name == EPMC_LOGGER and r.levelname == "INFO"
    ]
    assert len(records) == 1
    msg = records[0].getMessage()
    assert "1 paper" in msg
    assert "1 papers" not in msg


@respx.mock
async def test_oa_status_no_skip_log_when_everything_annotated(client, caplog):
    """A batch whose papers were all annotated before the payload broke has
    nothing skipped, so it must stay silent instead of logging '0 papers'."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {"doi": "10.1/a", "isOpenAccess": "Y"},
                        {"doi": "10.1/a", "isOpenAccess": "Y"},
                        "garbage-row",
                    ]
                }
            },
        )
    )
    papers = [PaperMetadata(title="A", doi="10.1/a")]
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "oa"
    records = [r for r in caplog.records if r.name == EPMC_LOGGER]
    assert records == []


@respx.mock
async def test_oa_status_duplicate_response_rows_annotate_once(client):
    """Duplicate rows for one DOI must not double-annotate: first row wins."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {"doi": "10.1/a", "isOpenAccess": "Y", "pmcid": "PMC1"},
                        {"doi": "10.1/a", "isOpenAccess": "N", "pmcid": "PMC2"},
                    ]
                }
            },
        )
    )
    papers = [PaperMetadata(title="A1", doi="10.1/a")]
    await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "oa"
    assert papers[0].pmcid == "PMC1"


@respx.mock
async def test_oa_status_single_row_annotates_doi_and_pmid_buckets(client):
    """One Europe PMC row can answer both a DOI clause and an EXT_ID clause —
    when the batch holds the same work under two identifier shapes, both copies
    must be annotated."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {
                            "doi": "10.1/a",
                            "pmid": "111",
                            "isOpenAccess": "Y",
                            "pmcid": "PMC1",
                        },
                    ]
                }
            },
        )
    )
    papers = [
        PaperMetadata(title="A", doi="10.1/a", pmid="111"),
        PaperMetadata(title="B", pmid="111"),
    ]
    await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "oa"
    assert papers[1].oa_status == "oa"
    assert papers[1].pmcid == "PMC1"


@respx.mock
async def test_oa_status_doi_paper_matched_on_pmid_only_row(client):
    """A paper that has both a DOI and a PMID must survive a Europe PMC row
    that carries only the PMID — the DOI may not be indexed upstream yet."""
    route = respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {"pmid": "111", "isOpenAccess": "Y", "pmcid": "PMC1"},
                    ]
                }
            },
        )
    )
    papers = [PaperMetadata(title="A", doi="10.1/a", pmid="111")]
    await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "oa"
    assert papers[0].pmcid == "PMC1"
    query = route.calls.last.request.url.params["query"]
    assert 'DOI:"10.1/a"' in query
    assert 'EXT_ID:"111"' in query


@respx.mock
async def test_oa_status_skip_log_counts_dual_identifier_paper_once(client, caplog):
    """A paper contributes two query clauses but is one paper: on a failed
    batch the skip log must say '1 paper', never '2 papers'."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(500, text="Server Error")
    )
    papers = [PaperMetadata(title="A", doi="10.1/a", pmid="111")]
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    records = [
        r for r in caplog.records
        if r.name == EPMC_LOGGER and r.levelname == "INFO"
    ]
    assert len(records) == 1
    assert "1 paper" in records[0].getMessage()
    assert "1 papers" not in records[0].getMessage()


@respx.mock
async def test_oa_status_dual_identifier_paper_annotated_then_bad_row_logs_nothing(
    client, caplog
):
    """One paper reached through both its DOI and its PMID bucket is annotated
    once; a malformed row after it leaves nothing skipped, so nothing is logged."""
    respx.get(url__startswith=EPMC).mock(
        return_value=httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {"doi": "10.1/a", "pmid": "111", "isOpenAccess": "Y"},
                        "garbage-row",
                    ]
                }
            },
        )
    )
    papers = [PaperMetadata(title="A", doi="10.1/a", pmid="111")]
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    assert papers[0].oa_status == "oa"
    records = [r for r in caplog.records if r.name == EPMC_LOGGER]
    assert records == []


# Europe PMC answers HTTP 400/414 once a request URL passes ~7.7 KB (measured against
# the live service on 2026-10-02: 7,608 B accepted, 7,839 B rejected).
EPMC_MAX_URL = 7_700


def _dual_id_papers(n):
    return [
        PaperMetadata(
            title=f"P{i}", doi=f"10.1016/j.jtest.2023.{i:05d}", pmid=str(100000 + i)
        )
        for i in range(n)
    ]


def _fake_europe_pmc(papers, fail_doi=None):
    """Fake Europe PMC search: one row per requested DOI, cut to pageSize; HTTP 414
    past the URL limit; HTTP 500 for any request that asks for `fail_doi`."""
    by_doi = {p.doi: p for p in papers}

    def handler(request):
        if len(str(request.url)) > EPMC_MAX_URL:
            return httpx.Response(414, text="Request-URI Too Large")
        query = request.url.params["query"]
        if fail_doi is not None and f'DOI:"{fail_doi}"' in query:
            return httpx.Response(500, text="Server Error")
        rows = [
            {"doi": clause[5:-1], "pmid": by_doi[clause[5:-1]].pmid, "isOpenAccess": "Y"}
            for clause in query.split(" OR ")
            if clause.startswith('DOI:"')
        ]
        page_size = int(request.url.params["pageSize"])
        return httpx.Response(200, json={"resultList": {"result": rows[:page_size]}})

    return handler


@respx.mock
async def test_oa_status_fifty_papers_cost_one_request(client):
    """`search_papers` never passes more than 50 papers (server.py clamps
    num_results); that page must stay a single Europe PMC request."""
    papers = _dual_id_papers(50)
    route = respx.get(url__startswith=EPMC).mock(side_effect=_fake_europe_pmc(papers))
    await annotate_oa_status(papers, client)
    assert route.call_count == 1
    assert sum(p.oa_status == "oa" for p in papers) == 50


@respx.mock
async def test_oa_status_large_batch_is_split_below_the_url_limit(client):
    """Past ~110 papers carrying both identifiers, one query outgrows Europe
    PMC's URL limit and the whole batch fails. Every request must stay under
    it, and every paper must still be annotated."""
    papers = _dual_id_papers(120)
    respx.get(url__startswith=EPMC).mock(side_effect=_fake_europe_pmc(papers))
    await annotate_oa_status(papers, client)
    assert sum(p.oa_status == "oa" for p in papers) == 120


@respx.mock
async def test_oa_status_failed_chunk_leaves_only_its_own_papers_unknown(client, caplog):
    """One failed request must cost only the papers it carried, and say so once."""
    papers = _dual_id_papers(120)  # chunks of 50 / 50 / 20
    respx.get(url__startswith=EPMC).mock(
        side_effect=_fake_europe_pmc(papers, fail_doi=papers[50].doi)
    )
    with caplog.at_level(logging.INFO, logger=EPMC_LOGGER):
        await annotate_oa_status(papers, client)
    statuses = [p.oa_status for p in papers]
    assert statuses[:50] == ["oa"] * 50
    assert statuses[50:100] == ["unknown"] * 50
    assert statuses[100:] == ["oa"] * 20
    records = [
        r for r in caplog.records
        if r.name == EPMC_LOGGER and r.levelname == "INFO"
    ]
    assert len(records) == 1
    assert "50 papers" in records[0].getMessage()


@respx.mock
async def test_mirror_fallback(client, monkeypatch):
    respx.get(url__startswith="https://mirror1.org").mock(return_value=httpx.Response(500))
    respx.get(url__startswith="https://mirror2.org").mock(
        return_value=httpx.Response(
            200,
            text='<html><iframe src="//cdn.mirror.example/tree/10.1038/test.pdf#view=fitH"></iframe></html>',
        )
    )
    pdf_route = respx.get(url__regex=r"https://cdn\.mirror\.example/.*\.pdf").mock(
        return_value=httpx.Response(200, content=b"%PDF-mirror-data")
    )
    monkeypatch.setattr(
        "scholar_mcp.providers.mirrors.pdf_bytes_to_text", lambda b: "Mirror Extracted Content"
    )
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org", "https://mirror2.org"], settings=settings)
    res = await provider.fetch_full_text(IdentifierMap(doi="10.1038/test"))
    assert res is not None and res.source == "mirror"
    assert "Mirror Extracted Content" in res.content
    assert pdf_route.called
    assert pdf_route.calls.last.request.headers.get("referer") == "https://mirror2.org/10.1038/test"


@respx.mock
async def test_mirror_passes_referer_header_from_redirected_url(client, monkeypatch):
    """Some upstream PDF hosts block requests lacking a Referer header."""
    respx.get("https://mirror1.org/10.1038/redirected").mock(
        return_value=httpx.Response(
            301,
            headers={"Location": "https://landing-page.org/10.1038/redirected"},
        )
    )
    respx.get("https://landing-page.org/10.1038/redirected").mock(
        return_value=httpx.Response(
            200,
            text='<html><iframe src="https://upstream.org/paper.pdf"></iframe></html>',
        )
    )
    pdf_route = respx.get("https://upstream.org/paper.pdf").mock(
        return_value=httpx.Response(200, content=b"%PDF-redirected-data")
    )
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)
    pdf_bytes, pdf_url = await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/redirected"))
    assert pdf_bytes == b"%PDF-redirected-data"
    assert pdf_url == "https://upstream.org/paper.pdf"
    assert pdf_route.called
    assert pdf_route.calls.last.request.headers.get("referer") == "https://landing-page.org/10.1038/redirected"


@respx.mock
async def test_mirror_retries_without_referer_when_hotlink_protected(client):
    """Hosts configured with `valid_referers none …` reject a foreign Referer but
    serve a bare request, so a blocked fetch must be retried without the header."""
    seen: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("referer"))
        if request.headers.get("referer"):
            return httpx.Response(403, text="<html>Hotlink denied</html>")
        return httpx.Response(200, content=b"%PDF-hotlink-data")

    respx.get(url__startswith="https://mirror1.org").mock(
        return_value=httpx.Response(
            200,
            text='<html><iframe src="https://pdf-host.org/paper.pdf"></iframe></html>',
        )
    )
    respx.get("https://pdf-host.org/paper.pdf").mock(side_effect=_handler)
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    pdf_bytes, pdf_url = await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test"))

    assert pdf_bytes == b"%PDF-hotlink-data"
    assert pdf_url == "https://pdf-host.org/paper.pdf"
    assert seen == ["https://mirror1.org/10.1038/test", None]


@respx.mock
async def test_mirror_does_not_retry_bare_when_host_fails(client):
    """A 5xx is not a Referer problem. Paying a second fetch for it burns the
    resolver budget that the remaining mirrors need."""
    seen: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("referer"))
        return httpx.Response(500, text="upstream boom")

    respx.get(url__startswith="https://mirror1.org").mock(
        return_value=httpx.Response(
            200,
            text='<html><iframe src="https://pdf-host.org/paper.pdf"></iframe></html>',
        )
    )
    respx.get("https://pdf-host.org/paper.pdf").mock(side_effect=_handler)
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    pdf_bytes, pdf_url = await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test"))

    assert pdf_bytes is None and pdf_url is None
    assert seen == ["https://mirror1.org/10.1038/test"]


@respx.mock
async def test_mirror_retries_bare_when_referer_gets_bot_challenge(client):
    """A challenge page is a refusal, not a failure — the header is still the
    plausible cause, so the bare retry must still fire."""
    seen: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("referer"))
        if request.headers.get("referer"):
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text="<html>Just a moment...</html>",
            )
        return httpx.Response(200, content=b"%PDF-challenge-cleared")

    respx.get(url__startswith="https://mirror1.org").mock(
        return_value=httpx.Response(
            200,
            text='<html><iframe src="https://pdf-host.org/paper.pdf"></iframe></html>',
        )
    )
    respx.get("https://pdf-host.org/paper.pdf").mock(side_effect=_handler)
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    pdf_bytes, _ = await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test"))

    assert pdf_bytes == b"%PDF-challenge-cleared"
    assert seen == ["https://mirror1.org/10.1038/test", None]


@pytest.mark.parametrize("status", [405, 202])
@respx.mock
async def test_mirror_other_refusals_of_referer_request_buy_no_bare_retry(client, status):
    """Only 401/403 say the host rejected the Referer; other refusal statuses
    are failed requests and must not cost a second ladder."""
    seen: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("referer"))
        if request.headers.get("referer"):
            return httpx.Response(status)
        return httpx.Response(200, content=b"%PDF-bare")

    respx.get(url__startswith="https://mirror1.org").mock(
        return_value=httpx.Response(
            200,
            text='<html><iframe src="https://pdf-host.org/paper.pdf"></iframe></html>',
        )
    )
    respx.get("https://pdf-host.org/paper.pdf").mock(side_effect=_handler)
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    pdf_bytes, _ = await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test"))

    assert pdf_bytes is None
    assert seen == ["https://mirror1.org/10.1038/test"]


@respx.mock
async def test_mirror_never_starts_a_solve_its_timeout_would_kill(client, identities):
    challenge = httpx.Response(403, html="<html><title>Just a moment...</title></html>")
    respx.get(url__startswith="https://mirror1.org").mock(return_value=challenge)
    identities(default=challenge)
    solves: list[str] = []

    class _Solver:
        async def clearance(self, url, wait_s, *, log_url, deadline=None, ready=None):
            solves.append(url)
            return None

    client.cf_solver = _Solver()
    # Under the 5 s a solve needs: the mirror's own alarm would kill one.
    settings = Settings(enable_browser_fallback=False, mirror_timeout_s=3.0)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    assert await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test")) == (None, None)

    assert solves == []


@respx.mock
async def test_mirror_refused_landing_recovered_through_impersonation(client, identities):
    respx.get("https://mirror1.org/10.1038/test").mock(return_value=httpx.Response(403))
    identities(
        safari=httpx.Response(
            200,
            html='<html><iframe src="https://pdf-host.org/paper.pdf"></iframe></html>',
            request=httpx.Request("GET", "https://mirror1.org/10.1038/test"),
        )
    )
    respx.get("https://pdf-host.org/paper.pdf").mock(
        return_value=httpx.Response(200, content=b"%PDF-landing")
    )
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    pdf_bytes, pdf_url = await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test"))

    assert pdf_bytes == b"%PDF-landing"
    assert pdf_url == "https://pdf-host.org/paper.pdf"


@respx.mock
async def test_mirror_refused_pdf_tries_identities_once_after_bare_retry(client, identities):
    respx.get(url__startswith="https://mirror1.org").mock(
        return_value=httpx.Response(
            200,
            text='<html><iframe src="https://pdf-host.org/paper.pdf"></iframe></html>',
        )
    )
    respx.get("https://pdf-host.org/paper.pdf").mock(return_value=httpx.Response(403))
    fake = identities(safari=httpx.Response(200, content=b"%PDF-impersonated"))
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    pdf_bytes, _ = await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test"))

    assert pdf_bytes == b"%PDF-impersonated"
    assert fake.tried == ["safari"]
    assert "Referer" not in fake.calls[0]["headers"]


class _FakeCamoufox(NamedTuple):
    """State captured by the fake browser; a bare tuple hid the third field."""

    attempts: list[bool]
    urls: list[str]
    headers: list[dict]
    sleeps: list[int]


def _install_fake_camoufox(
    monkeypatch,
    rendered_html="",
    pdf_bytes=b"%PDF-1.5-fake-data",
    final_url=None,
    browser_status=200,
    abort_goto=False,
    content_script=None,
):
    """Fake camoufox.async_api. ``content_script`` replays one entry per
    page.content() call instead of ``rendered_html``: an Exception is raised,
    a string returned, and the last entry repeats."""
    import sys
    import types

    attempts: list[bool] = []
    captured_urls: list[str] = []
    captured_headers: list[dict] = []
    captured_sleeps: list[int] = []

    class _FakeResponse:
        status = browser_status

        async def body(self):
            return pdf_bytes

    class _FakeRequest:
        async def get(self, url, headers=None, *a, **k):
            captured_headers.append(headers or {})
            return _FakeResponse()

    class _FakePage:
        def __init__(self):
            self.request = _FakeRequest()
            self.url = ""
            self._reads = list(content_script or [])

        async def goto(self, url, *a, **k):
            captured_urls.append(url)
            if abort_goto:
                # The production helper matches on the message, not the
                # playwright Error type: that module is faked out in tests.
                raise RuntimeError(
                    "Page.goto: NS_BINDING_ABORTED; maybe frame was detached?"
                )
            # A real page reports the URL it landed on after redirects.
            self.url = final_url or url
            return None

        async def wait_for_timeout(self, ms):
            captured_sleeps.append(ms)

        async def content(self):
            if not self._reads:
                return rendered_html
            entry = self._reads.pop(0) if len(self._reads) > 1 else self._reads[0]
            if isinstance(entry, Exception):
                raise entry
            return entry

    class _FakeBrowser:
        async def new_page(self, *a, **k):
            return _FakePage()

    class _FakeCamoufoxContext:
        async def __aenter__(self):
            attempts.append(True)
            return _FakeBrowser()

        async def __aexit__(self, *exc):
            return False

    def _fake_async_camoufox(**launch_options):
        return _FakeCamoufoxContext()

    api_mod = types.ModuleType("camoufox.async_api")
    api_mod.AsyncCamoufox = _fake_async_camoufox
    camoufox_mod = types.ModuleType("camoufox")
    camoufox_mod.async_api = api_mod
    monkeypatch.setitem(sys.modules, "camoufox", camoufox_mod)
    monkeypatch.setitem(sys.modules, "camoufox.async_api", api_mod)
    return _FakeCamoufox(attempts, captured_urls, captured_headers, captured_sleeps)


def test_landing_url_falls_back_for_non_http_urls():
    """`page.url` is "about:blank" when navigation lands nowhere; that must not
    become a Referer, and must not become the base for relative PDF paths."""
    from scholar_mcp.providers.mirrors import _landing_url

    assert _landing_url("https://mirror1.org/10.1038/test", "https://m/x") == (
        "https://mirror1.org/10.1038/test"
    )
    assert _landing_url("http://mirror1.org/10.1038/test", "https://m/x") == (
        "http://mirror1.org/10.1038/test"
    )
    assert _landing_url("about:blank", "https://m/x") == "https://m/x"
    assert _landing_url("", "https://m/x") == "https://m/x"
    assert _landing_url(None, "https://m/x") == "https://m/x"


def test_mirror_extract_pdf_url_resolves_relative_path():
    html = '<html><iframe src="/storage/10.1038/test.pdf#view=fitH"></iframe></html>'
    res = _extract_pdf_url(html, base_url="https://mirror1.org/10.1038/test")
    assert res == "https://mirror1.org/storage/10.1038/test.pdf"

    html_embed = '<html><embed src="/tree/10.1038/test.pdf"/></html>'
    res_embed = _extract_pdf_url(html_embed, base_url="https://mirror1.org/10.1038/test")
    assert res_embed == "https://mirror1.org/tree/10.1038/test.pdf"


@respx.mock
async def test_failing_mirror_deprioritized_on_next_call(client):
    """A mirror that fails gets a penalty; the next call tries healthy
    mirrors first (stable sort keeps config order among zero penalties)."""
    respx.get(url__startswith="https://m1.org").mock(side_effect=httpx.ConnectError("down"))
    respx.get(url__startswith="https://m2.org").mock(
        return_value=httpx.Response(
            200,
            text='<html><iframe src="https://cdn.mirror.example/deprio.pdf"></iframe></html>',
        )
    )
    respx.get(url__regex=r"https://cdn\.mirror\.example/.*\.pdf").mock(
        return_value=httpx.Response(200, content=b"%PDF-deprio")
    )
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(
        client, mirrors=["https://m1.org", "https://m2.org"], settings=settings
    )
    ids = IdentifierMap(doi="10.1/deprio")
    b1, _ = await provider.fetch_pdf_bytes(ids)
    assert b1
    first_call_calls = len(respx.calls)
    b2, _ = await provider.fetch_pdf_bytes(ids)
    assert b2
    later_hosts = [str(c.request.url.host) for c in respx.calls[first_call_calls:]]
    assert later_hosts[0] == "m2.org"
    if "m1.org" in later_hosts:
        assert later_hosts.index("m2.org") < later_hosts.index("m1.org")


@respx.mock
async def test_mirror_tier_respects_tier_deadline(client):
    """The whole mirror tier is bounded, not just each mirror: 7 mirrors x a
    slow per-mirror timeout must not add up past mirror_tier_timeout_s."""
    async def _slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(503)

    mirrors = [f"https://t{i}.org" for i in range(7)]
    for m in mirrors:
        respx.get(url__startswith=m).mock(side_effect=_slow)
    settings = Settings(
        enable_browser_fallback=False,
        mirror_timeout_s=1.0,
        mirror_tier_timeout_s=2.0,
    )
    provider = MirrorProvider(client, mirrors=mirrors, settings=settings)
    start = time.monotonic()
    b, _ = await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1/tier"))
    elapsed = time.monotonic() - start
    assert b is None
    assert elapsed < 5.0, f"mirror tier outlived its deadline: {elapsed:.1f}s"


@respx.mock
async def test_mirror_attempt_respects_per_mirror_timeout(client):
    """Each mirror gets at most mirror_timeout_s; a slow mirror must
    not burn the whole waterfall budget before the next mirror is tried."""
    async def _slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, text="too late")

    respx.get(url__startswith="https://slow.org").mock(side_effect=_slow)
    respx.get(url__startswith="https://fast.org").mock(
        return_value=httpx.Response(
            200,
            text='<html><iframe src="https://cdn.mirror.example/fast.pdf"></iframe></html>',
        )
    )
    respx.get(url__regex=r"https://cdn\.mirror\.example/.*\.pdf").mock(
        return_value=httpx.Response(200, content=b"%PDF-fast")
    )
    settings = Settings(enable_browser_fallback=False, mirror_timeout_s=0.2)
    provider = MirrorProvider(
        client, mirrors=["https://slow.org", "https://fast.org"], settings=settings
    )
    start = time.monotonic()
    b, _ = await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1/slow"))
    elapsed = time.monotonic() - start
    assert b
    assert elapsed < 2.0


@respx.mock
async def test_mirror_all_mirrors_down_is_miss(client, monkeypatch):
    respx.get(url__regex=r"https://mirror\d\.org.*").mock(return_value=httpx.Response(503))
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org", "https://mirror2.org"], settings=settings)
    assert await provider.fetch_full_text(IdentifierMap(doi="10.1038/test")) is None


@respx.mock
async def test_mirror_fetch_pdf_bytes_ignores_non_pdf_content(client):
    """When a mirror returns HTML/error page instead of PDF bytes, it should be ignored."""
    respx.get(url__startswith="https://mirror1.org").mock(
        return_value=httpx.Response(
            200,
            text='<html><iframe src="https://mirror1.org/paper.pdf"></iframe></html>',
        )
    )
    respx.get("https://mirror1.org/paper.pdf").mock(
        return_value=httpx.Response(200, content=b"<html>Cloudflare error</html>")
    )
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)
    pdf_bytes, pdf_url = await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test"))
    assert pdf_bytes is None
    assert pdf_url is None


@pytest.mark.parametrize(
    "page",
    [
        '<title>Verification - Library</title>'
        '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>',
        '<title translate="ru:title">Library: проверка на робота</title>'
        '<script src="/scripts/altcha.min.js" type="module"></script>',
    ],
    ids=["turnstile", "altcha"],
)
@respx.mock
async def test_mirror_reports_verification_and_skips_browser(client, monkeypatch, caplog, page):
    landing = respx.get("https://mirror1.org/10.1038/test").mock(
        return_value=httpx.Response(200, html=page),
    )
    browser = _install_fake_camoufox(monkeypatch)
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    with caplog.at_level(logging.INFO, logger="scholar_mcp.providers.mirrors"):
        assert await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test")) == (None, None)

    assert landing.call_count == 1
    assert browser.attempts == []
    assert any("requires verification" in record.message for record in caplog.records)


@respx.mock
async def test_mirror_verification_does_not_disable_browser_for_other_mirrors(client, monkeypatch):
    respx.get("https://mirror1.org/10.1038/test").mock(
        return_value=httpx.Response(
            200,
            html='<title>Robot check</title><script src="/scripts/altcha.min.js"></script>',
        ),
    )
    respx.get("https://mirror2.org/10.1038/test").mock(return_value=httpx.Response(404))
    browser = _install_fake_camoufox(monkeypatch, rendered_html='<embed src="/paper.pdf">')
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org", "https://mirror2.org"], settings=settings)

    assert await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test")) == (
        b"%PDF-1.5-fake-data",
        "https://mirror2.org/paper.pdf",
    )
    assert browser.urls == ["https://mirror2.org/10.1038/test"]


@respx.mock
async def test_mirror_browser_does_not_fetch_pdf_links_on_verification_pages(client, monkeypatch):
    respx.get("https://mirror1.org/10.1038/test").mock(return_value=httpx.Response(404))
    browser = _install_fake_camoufox(
        monkeypatch,
        rendered_html='<title>Verification</title>'
        '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
        '<embed src="/placeholder.pdf">',
    )
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    assert await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test")) == (None, None)
    assert browser.headers == []


@respx.mock
async def test_mirror_article_with_verification_widget_still_serves_pdf(client):
    respx.get("https://mirror1.org/10.1038/test").mock(
        return_value=httpx.Response(
            200,
            html='<title>Journal article</title>'
            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
            '<embed src="/paper.pdf">',
        ),
    )
    respx.get("https://mirror1.org/paper.pdf").mock(
        return_value=httpx.Response(200, content=b"%PDF-article"),
    )
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    assert await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test")) == (
        b"%PDF-article",
        "https://mirror1.org/paper.pdf",
    )


@respx.mock
async def test_mirror_camoufox_fallback_when_http_blocked(client, monkeypatch):
    respx.get(url__regex=r"https://mirror\d\.org.*").mock(return_value=httpx.Response(403))
    rendered_html = '<html><embed src="https://sci-pdf.org/paper.pdf" type="application/pdf"/></html>'
    fake = _install_fake_camoufox(monkeypatch, rendered_html=rendered_html)
    monkeypatch.setattr(
        "scholar_mcp.providers.mirrors.pdf_bytes_to_text", lambda b: "Camoufox Mirror Content"
    )
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)
    res = await provider.fetch_full_text(IdentifierMap(doi="10.1038/test"))
    assert res is not None and res.source == "mirror"
    assert "Camoufox Mirror Content" in res.content
    assert len(fake.attempts) == 1
    assert "https://mirror1.org/10.1038/test" in fake.urls
    assert len(fake.headers) == 1
    assert fake.headers[0].get("Referer") == "https://mirror1.org/10.1038/test"


@respx.mock
async def test_mirror_camoufox_uses_final_page_url_as_referer(client, monkeypatch):
    """A mirror that redirects must be referenced by the page it landed on, not by
    the requested URL — and relative PDF paths must resolve against it."""
    respx.get(url__regex=r"https://mirror\d\.org.*").mock(return_value=httpx.Response(403))
    rendered_html = '<html><embed src="paper.pdf" type="application/pdf"/></html>'
    fake = _install_fake_camoufox(
        monkeypatch,
        rendered_html=rendered_html,
        final_url="https://landed.org/10.1038/test",
    )
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    pdf_bytes, pdf_url = await provider._fetch_via_camoufox("10.1038/test")

    assert pdf_bytes == b"%PDF-1.5-fake-data"
    assert pdf_url == "https://landed.org/10.1038/paper.pdf"
    assert fake.headers[0].get("Referer") == "https://landed.org/10.1038/test"


@respx.mock
async def test_mirror_camoufox_tolerates_aborted_goto(client, monkeypatch):
    """A bot-shield interstitial navigates the page itself; when that
    redirect races the goto, Playwright raises NS_BINDING_ABORTED. The abort
    means the interstitial is working, not that the mirror failed: the
    landing page is still read once it settles and the mirror is not
    skipped."""
    respx.get(url__regex=r"https://mirror\d\.org.*").mock(return_value=httpx.Response(403))
    rendered_html = '<html><embed src="https://sci-pdf.org/paper.pdf" type="application/pdf"/></html>'
    fake = _install_fake_camoufox(
        monkeypatch, rendered_html=rendered_html, abort_goto=True
    )
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    pdf_bytes, pdf_url = await provider._fetch_via_camoufox("10.1038/test")

    assert pdf_bytes == b"%PDF-1.5-fake-data"
    assert pdf_url == "https://sci-pdf.org/paper.pdf"
    assert fake.urls == ["https://mirror1.org/10.1038/test"]


@respx.mock
async def test_mirror_camoufox_falls_through_to_http_without_bare_retry(client, monkeypatch):
    """When the browser fetch is refused, the httpx fall-through still sends the
    Referer, but must not spend a third, bare request: a real browser session was
    already turned away, so the barest request has strictly less to offer."""
    respx.get(url__regex=r"https://mirror\d\.org.*").mock(return_value=httpx.Response(403))
    seen: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("referer"))
        return httpx.Response(403, text="<html>denied</html>")

    respx.get("https://sci-pdf.org/paper.pdf").mock(side_effect=_handler)
    rendered_html = (
        '<html><embed src="https://sci-pdf.org/paper.pdf" type="application/pdf"/></html>'
    )
    _install_fake_camoufox(monkeypatch, rendered_html=rendered_html, browser_status=403)
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    pdf_bytes, pdf_url = await provider._fetch_via_camoufox("10.1038/test")

    assert pdf_bytes is None and pdf_url is None
    assert seen == ["https://mirror1.org/10.1038/test"]


@respx.mock
async def test_mirror_browser_fallback_disabled_skips_camoufox(client, monkeypatch):
    respx.get(url__regex=r"https://mirror\d\.org.*").mock(return_value=httpx.Response(403))
    fake = _install_fake_camoufox(monkeypatch, rendered_html="<html></html>")
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)
    res = await provider.fetch_full_text(IdentifierMap(doi="10.1038/test"))
    assert res is None
    assert len(fake.attempts) == 0


async def test_mirror_camoufox_import_error_gracefully_handled(client, monkeypatch):
    import builtins

    _real_import = builtins.__import__

    def _block_camoufox(name, *args, **kwargs):
        if "camoufox" in name:
            raise ImportError("no camoufox")
        return _real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _block_camoufox)
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)
    bytes_res, url_res = await provider._fetch_via_camoufox("10.1038/test")
    assert bytes_res is None
    assert url_res is None


async def test_mirror_without_mirrors_never_launches_browser(client, monkeypatch):
    """No mirror list is the default. A browser launch costs seconds and has
    no mirror to visit, so the provider must miss without starting one."""
    fake = _install_fake_camoufox(monkeypatch, rendered_html="<html></html>")
    provider = MirrorProvider(client, mirrors=[], settings=Settings(enable_browser_fallback=True))
    assert await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1038/test")) == (None, None)
    assert fake.attempts == []


async def test_mirror_without_doi_is_miss(client):
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)
    assert await provider.fetch_full_text(IdentifierMap(pmid="123")) is None


@respx.mock
async def test_mirror_whitespace_doi_is_miss(client):
    route = respx.get(url__startswith="https://mirror1.org").mock(
        return_value=httpx.Response(200, text="<html>home</html>")
    )
    settings = Settings(enable_browser_fallback=False)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)
    assert await provider.fetch_full_text(IdentifierMap(doi="   ")) is None
    pdf_bytes, pdf_url = await provider.fetch_pdf_bytes(IdentifierMap(doi="   "))
    assert pdf_bytes is None
    assert pdf_url is None
    assert route.call_count == 0


@respx.mock
async def test_mirror_camoufox_caps_mirror_attempts(client, monkeypatch):
    """Camoufox fallback must try at most _CAMOUFOX_MAX_MIRRORS mirrors,
    not all 5 provided."""
    mirrors = [f"https://m{i}.org" for i in range(5)]
    for m in mirrors:
        respx.get(url__startswith=m).mock(return_value=httpx.Response(403))
    # Camoufox returns no PDF from any mirror (empty HTML)
    fake = _install_fake_camoufox(monkeypatch, rendered_html="<html></html>")
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(client, mirrors=mirrors, settings=settings)
    await provider._fetch_via_camoufox("10.1038/test")
    from scholar_mcp.providers.mirrors import _CAMOUFOX_MAX_MIRRORS
    assert len(fake.urls) == _CAMOUFOX_MAX_MIRRORS


@respx.mock
async def test_pubmed_fetch_abstract_structured_labels(client):
    efetch_xml = """<?xml version="1.0" encoding="UTF-8"?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>99999999</PMID>
      <Article>
        <ArticleTitle>A Trial of Treatment</ArticleTitle>
        <Abstract>
          <AbstractText Label="BACKGROUND">Cancer is a complex disease.</AbstractText>
          <AbstractText Label="METHODS">We conducted a randomized trial.</AbstractText>
          <AbstractText Label="RESULTS">Survival improved significantly.</AbstractText>
          <AbstractText Label="CONCLUSIONS">Treatment was effective.</AbstractText>
        </Abstract>
        <AuthorList>
          <Author><LastName>Smith</LastName><ForeName>John</ForeName></Author>
        </AuthorList>
        <Journal><Title>Journal of Clinical Medicine</Title></Journal>
        <ArticleIdList>
          <ArticleId IdType="doi">10.1000/182</ArticleId>
        </ArticleIdList>
      </Article>
    </MedlineCitation>
  </PubmedArticle>
</PubmedArticleSet>"""

    respx.get(url__startswith="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi").mock(
        return_value=httpx.Response(200, text=efetch_xml)
    )

    provider = PubMedProvider(client, Settings())
    meta = await provider.fetch_abstract(IdentifierMap(pmid="99999999"))

    assert meta is not None
    assert meta.title == "A Trial of Treatment"
    assert "BACKGROUND: Cancer is a complex disease." in meta.abstract
    assert "METHODS: We conducted a randomized trial." in meta.abstract
    assert "RESULTS: Survival improved significantly." in meta.abstract
    assert "CONCLUSIONS: Treatment was effective." in meta.abstract


@respx.mock
async def test_pubmed_fetch_abstract_ignores_reference_list_dois(client):
    """The EFetch document nests one ArticleIdList per cited reference under
    ReferenceList. The article's own DOI must come from the record's own
    ArticleIdList/ELocationID, never from a cited reference."""
    efetch_xml = """<?xml version="1.0" encoding="UTF-8"?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>39770434</PMID>
      <Article>
        <Journal><Title>Pharmaceuticals</Title></Journal>
        <ELocationID EIdType="doi" ValidYN="Y">10.3390/ph17121592</ELocationID>
        <ArticleTitle>Do Major Pharmacovigilance Databases Support Evidence of \
Fetotoxicity?</ArticleTitle>
        <Abstract><AbstractText>NSAIDs are fetotoxic.</AbstractText></Abstract>
        <AuthorList>
          <Author><LastName>Dathe</LastName><ForeName>Katarina</ForeName></Author>
        </AuthorList>
      </Article>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>
        <ArticleId IdType="pubmed">39770434</ArticleId>
        <ArticleId IdType="doi">10.3390/ph17121592</ArticleId>
        <ArticleId IdType="pmc">PMC11676342</ArticleId>
      </ArticleIdList>
      <ReferenceList>
        <Reference>
          <Citation>Earlier related work (2015)</Citation>
          <ArticleIdList>
            <ArticleId IdType="pubmed">25645319</ArticleId>
            <ArticleId IdType="doi">10.1007/s00404-015-3648-7</ArticleId>
          </ArticleIdList>
        </Reference>
        <Reference>
          <Citation>Another cited paper (2014)</Citation>
          <ArticleIdList>
            <ArticleId IdType="doi">10.1111/1471-0528.12653</ArticleId>
          </ArticleIdList>
        </Reference>
      </ReferenceList>
    </PubmedData>
  </PubmedArticle>
</PubmedArticleSet>"""

    respx.get(url__startswith="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi").mock(
        return_value=httpx.Response(200, text=efetch_xml)
    )

    provider = PubMedProvider(client, Settings())
    meta = await provider.fetch_abstract(IdentifierMap(pmid="39770434"))

    assert meta is not None
    assert meta.doi == "10.3390/ph17121592"
    assert meta.doi != "10.1007/s00404-015-3648-7"
    assert meta.doi != "10.1111/1471-0528.12653"


def _efetch_xml(article_ids: str, elocation: str = "", reference_ids: str = "") -> str:
    """Build a minimal one-record EFetch document.

    ``article_ids`` populates the record's own PubmedData/ArticleIdList,
    ``reference_ids`` populates a single cited reference's ArticleIdList.
    """
    references = ""
    if reference_ids:
        references = f"""
      <ReferenceList>
        <Reference>
          <Citation>Cited work</Citation>
          <ArticleIdList>{reference_ids}</ArticleIdList>
        </Reference>
      </ReferenceList>"""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>39770434</PMID>
      <Article>
        <Journal><Title>Pharmaceuticals</Title></Journal>{elocation}
        <ArticleTitle>Do Major Pharmacovigilance Databases Support Evidence?</ArticleTitle>
        <Abstract><AbstractText>NSAIDs are fetotoxic.</AbstractText></Abstract>
        <AuthorList>
          <Author><LastName>Dathe</LastName><ForeName>Katarina</ForeName></Author>
        </AuthorList>
      </Article>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>{article_ids}</ArticleIdList>{references}
    </PubmedData>
  </PubmedArticle>
</PubmedArticleSet>"""


def _mock_efetch(xml: str) -> None:
    respx.get(url__startswith="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi").mock(
        return_value=httpx.Response(200, text=xml)
    )


@respx.mock
async def test_pubmed_fetch_abstract_uses_elocationid_when_no_own_doi_id(client):
    """Some records carry the DOI only in Article/ELocationID. The record's own
    ArticleIdList then holds no doi entry, and the DOI must still be found there
    rather than falling through to a cited reference or to nothing."""
    _mock_efetch(
        _efetch_xml(
            article_ids=(
                '<ArticleId IdType="pubmed">39770434</ArticleId>'
                '<ArticleId IdType="pii">ph17121592</ArticleId>'
            ),
            elocation='<ELocationID EIdType="doi" ValidYN="Y">10.3390/ph17121592</ELocationID>',
            reference_ids='<ArticleId IdType="doi">10.1007/s00404-015-3648-7</ArticleId>',
        )
    )

    provider = PubMedProvider(client, Settings())
    meta = await provider.fetch_abstract(IdentifierMap(pmid="39770434"))

    assert meta is not None
    assert meta.doi == "10.3390/ph17121592"


@respx.mock
async def test_pubmed_fetch_abstract_skips_empty_own_doi_id(client):
    """An empty <ArticleId IdType="doi"/> in the record's own list must not end
    the scan; a later non-empty own entry is still the record's DOI."""
    _mock_efetch(
        _efetch_xml(
            article_ids=(
                '<ArticleId IdType="doi"></ArticleId>'
                '<ArticleId IdType="doi">10.3390/ph17121592</ArticleId>'
            ),
            reference_ids='<ArticleId IdType="doi">10.1007/s00404-015-3648-7</ArticleId>',
        )
    )

    provider = PubMedProvider(client, Settings())
    meta = await provider.fetch_abstract(IdentifierMap(pmid="39770434"))

    assert meta is not None
    assert meta.doi == "10.3390/ph17121592"


@respx.mock
async def test_pubmed_fetch_abstract_parses_own_pmcid(client):
    """The record's own PMC id sits in the same ArticleIdList as its DOI and is
    worth returning; a cited reference's PMC id is not the record's."""
    _mock_efetch(
        _efetch_xml(
            article_ids=(
                '<ArticleId IdType="pubmed">39770434</ArticleId>'
                '<ArticleId IdType="doi">10.3390/ph17121592</ArticleId>'
                '<ArticleId IdType="pmc">PMC11676342</ArticleId>'
            ),
            reference_ids=(
                '<ArticleId IdType="doi">10.1007/s00404-015-3648-7</ArticleId>'
                '<ArticleId IdType="pmc">PMC4321000</ArticleId>'
            ),
        )
    )

    provider = PubMedProvider(client, Settings())
    meta = await provider.fetch_abstract(IdentifierMap(pmid="39770434"))

    assert meta is not None
    assert meta.pmcid == "PMC11676342"



async def test_provider_last_error_is_per_request():
    """Providers are module-level singletons in server.py. A failing search
    running concurrently with a successful one must not leave its error on the
    attribute the successful call reads."""
    started = asyncio.Event()
    failed_done = asyncio.Event()

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"message": {"items": []}}

    async def slow_ok(url, **kwargs):
        started.set()
        await asyncio.sleep(0.05)
        return _Resp()

    async def fast_fail(url, **kwargs):
        return None

    async def run_ok():
        # Each task gets its own client: reassigning client.get from two
        # concurrent tasks races one patch over the other.
        client = AsyncHttpClient(
            settings=Settings(), max_retries=1, backoff_base=0.01
        )
        try:
            client.get = slow_ok
            provider = CrossRefProvider(client)
            await provider.search("ok query")
            await failed_done.wait()
            return provider.last_error
        finally:
            await client.aclose()

    async def run_fail():
        await started.wait()
        client = AsyncHttpClient(
            settings=Settings(), max_retries=1, backoff_base=0.01
        )
        try:
            client.get = fast_fail
            provider = CrossRefProvider(client)
            await provider.search("fail query")
            return provider.last_error
        finally:
            failed_done.set()

    ok_err, fail_err = await asyncio.gather(run_ok(), run_fail())
    assert fail_err == "transport"
    assert ok_err is None


async def test_mirror_penalty_is_capped(client, monkeypatch):
    """Penalties order the mirror list; they must not grow without bound as a
    long-lived process keeps retrying a dead mirror."""
    from scholar_mcp.providers.mirrors import MAX_MIRROR_PENALTY

    provider = MirrorProvider(
        client, mirrors=["https://m1.example"], settings=Settings(enable_browser_fallback=False)
    )

    async def always_none(url, **kwargs):
        return None

    monkeypatch.setattr(client, "get", always_none)
    for _ in range(MAX_MIRROR_PENALTY + 5):
        await provider.fetch_pdf_bytes(IdentifierMap(doi="10.1/x"))
    assert provider._mirror_penalties["https://m1.example"] == MAX_MIRROR_PENALTY


@respx.mock
async def test_pubmed_search_sends_ncbi_credentials(client):
    """Both E-utility calls of a search must carry api_key/email/tool
    (2.8 req/s without a key, 9 with one)."""
    esearch_route = respx.get(url__startswith=ESEARCH).mock(
        return_value=httpx.Response(200, json={"esearchresult": {"idlist": ["32000000"]}})
    )
    efetch_route = respx.get(url__startswith=EFETCH).mock(
        return_value=httpx.Response(200, text=_efetch_set(_pubmed_article("32000000")))
    )
    settings = Settings(pubmed_api_key="KEY123", pubmed_email="a@b.c", pubmed_tool="T")
    results = await PubMedProvider(client, settings).search("crispr", num_results=5)
    assert len(results) == 1
    for route in (esearch_route, efetch_route):
        params = route.calls.last.request.url.params
        assert params.get("api_key") == "KEY123"
        assert params.get("email") == "a@b.c"
        assert params.get("tool") == "T"


@respx.mock
async def test_pubmed_search_relaxes_long_query_preserving_filters(client):
    """An 8-token query ANDs to zero hits; the ladder rebuilds the
    author filter around the relaxed prefix and stops at the first hit."""
    def _router(request: httpx.Request) -> httpx.Response:
        term = request.url.params.get("term", "")
        if "theta" in term:
            return httpx.Response(200, json={"esearchresult": {"idlist": []}})
        return httpx.Response(200, json={"esearchresult": {"idlist": ["32000000"]}})

    esearch_route = respx.get(url__startswith=ESEARCH).mock(side_effect=_router)
    _mock_efetch(_efetch_set(_pubmed_article("32000000")))
    results = await PubMedProvider(client, Settings()).search(
        "alpha beta gamma delta epsilon zeta eta theta", author="Doudna J"
    )
    assert len(results) == 1
    assert results[0].pmid == "32000000"
    terms = [c.request.url.params.get("term", "") for c in esearch_route.calls]
    assert len(terms) == 2
    assert "theta" in terms[0] and '"Doudna J"[Author]' in terms[0]
    assert terms[1].startswith("alpha beta gamma delta epsilon")
    assert "zeta" not in terms[1]
    assert '"Doudna J"[Author]' in terms[1]
    assert "theta" not in terms[1]


@respx.mock
async def test_pubmed_search_does_not_relax_on_esearch_error(client):
    esearch_route = respx.get(url__startswith=ESEARCH).mock(
        return_value=httpx.Response(500)
    )
    provider = PubMedProvider(client, Settings())
    results = await provider.search("alpha beta gamma delta epsilon zeta eta theta")
    assert results == []
    assert provider.last_error is not None
    assert len(esearch_route.calls) == 1


@respx.mock
async def test_pubmed_search_parses_bookshelf_records(client):
    """StatPearls and other Bookshelf chapters are frequent Best Match hits;
    EFetch returns them as PubmedBookArticle, not PubmedArticle."""
    respx.get(url__startswith=ESEARCH).mock(
        return_value=httpx.Response(200, json={"esearchresult": {"idlist": ["28613625"]}})
    )
    _mock_efetch(_efetch_set(_STATPEARLS_RECORD))
    results = await PubMedProvider(client, Settings()).search("dengue", num_results=5)
    assert len(results) == 1
    book = results[0]
    assert book.title == "Dengue Fever"
    assert book.venue == "StatPearls"
    assert book.year == "2025"
    assert book.abstract == "Dengue is a mosquito-borne viral infection."
    assert book.authors == ["Thomas J Schaefer"]  # chapter authors, not book editors
    assert book.study_type == "Review"


@respx.mock
async def test_pubmed_search_keeps_esearch_relevance_order(client):
    """esearch's order is NCBI's relevance ranking; EFetch does not promise it."""
    respx.get(url__startswith=ESEARCH).mock(
        return_value=httpx.Response(200, json={"esearchresult": {"idlist": ["2", "1"]}})
    )
    _mock_efetch(_efetch_set(_pubmed_article("1"), _pubmed_article("2")))
    results = await PubMedProvider(client, Settings()).search("crispr", num_results=5)
    assert [p.pmid for p in results] == ["2", "1"]


@respx.mock
async def test_pubmed_search_efetch_failure_reports_error(client):
    respx.get(url__startswith=ESEARCH).mock(
        return_value=httpx.Response(200, json={"esearchresult": {"idlist": ["32000000"]}})
    )
    respx.get(url__startswith=EFETCH).mock(return_value=httpx.Response(500))
    provider = PubMedProvider(client, Settings())
    assert await provider.search("crispr", num_results=5) == []
    assert provider.last_error is not None


@respx.mock
async def test_pubmed_fetch_abstract_reads_bookshelf_record(client):
    _mock_efetch(_efetch_set(_STATPEARLS_RECORD))
    meta = await PubMedProvider(client, Settings()).fetch_abstract(IdentifierMap(pmid="28613625"))
    assert meta is not None
    assert meta.abstract == "Dengue is a mosquito-borne viral infection."


@respx.mock
async def test_pubmed_search_reads_own_pmid_not_comments_corrections(client):
    """A CommentsCorrections entry also carries a PMID (the notice's target).
    The record's own PMID lives in MedlineCitation."""
    record = _pubmed_article("32000000").replace(
        "</MedlineCitation>",
        "<CommentsCorrectionsList><CommentsCorrections RefType=\"RetractionIn\">"
        "<PMID>99999999</PMID></CommentsCorrections></CommentsCorrectionsList>"
        "</MedlineCitation>",
    )
    respx.get(url__startswith=ESEARCH).mock(
        return_value=httpx.Response(200, json={"esearchresult": {"idlist": ["32000000"]}})
    )
    _mock_efetch(_efetch_set(record))
    results = await PubMedProvider(client, Settings()).search("crispr", num_results=5)
    assert [p.pmid for p in results] == ["32000000"]


_MID_REDIRECT = RuntimeError(
    "Page.content: Unable to retrieve content because the page is navigating "
    "and changing the content."
)
_CLOUDFLARE_INTERSTITIAL = (
    "<html><head><title>Just a moment...</title></head>"
    "<body><div id='challenge-platform'></div></body></html>"
)
_MIRROR_PAGE = (
    '<html><embed src="https://sci-pdf.org/paper.pdf" type="application/pdf"/></html>'
)


@respx.mock
async def test_mirror_camoufox_waits_out_the_interstitial_after_an_aborted_goto(
    client, monkeypatch
):
    """The aborted goto leaves the page on the Cloudflare interstitial; the
    mirror's real page only replaces it once the challenge clears. The mirror
    must be read after that, not skipped for having no PDF link."""
    respx.get(url__regex=r"https://mirror\d\.org.*").mock(return_value=httpx.Response(403))
    fake = _install_fake_camoufox(
        monkeypatch,
        abort_goto=True,
        content_script=[_MID_REDIRECT, _CLOUDFLARE_INTERSTITIAL, _MIRROR_PAGE],
    )
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(client, mirrors=["https://mirror1.org"], settings=settings)

    pdf_bytes, pdf_url = await provider._fetch_via_camoufox("10.1038/test")

    assert pdf_bytes == b"%PDF-1.5-fake-data"
    assert pdf_url == "https://sci-pdf.org/paper.pdf"
    assert fake.sleeps == [500, 500]


@respx.mock
async def test_mirror_camoufox_skips_a_blocked_mirror_without_waiting(
    client, monkeypatch
):
    """Without an abort nothing says the interstitial is mid-challenge: a
    mirror that serves one is skipped at once, so it cannot spend the tier
    budget its sibling mirrors share."""
    fake = _install_fake_camoufox(
        monkeypatch, content_script=[_CLOUDFLARE_INTERSTITIAL]
    )
    settings = Settings(enable_browser_fallback=True)
    provider = MirrorProvider(
        client, mirrors=["https://mirror1.org", "https://mirror2.org"], settings=settings
    )

    assert await provider._fetch_via_camoufox("10.1038/test") == (None, None)
    assert fake.urls == [
        "https://mirror1.org/10.1038/test",
        "https://mirror2.org/10.1038/test",
    ]
    assert fake.sleeps == []
