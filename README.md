# scholar-mcp

Unified academic paper discovery and multi-tier waterfall full-text retrieval MCP server for AI assistants, research agents, and Claude Desktop.

![Python](https://img.shields.io/badge/python-3.14-blue)

---

## What is scholar-mcp?

`scholar-mcp` gives LLMs and AI agents structured access to scientific literature. It unifies PubMed discovery, CrossRef metadata, OpenAlex citation data, and Semantic Scholar recommendations with a 6-tier waterfall resolver that converts full-text academic papers into token-efficient, clean Markdown with citation noise and XML artifacts removed.

### 6-Tier Waterfall Resolver

When resolving paper full text from a DOI, PMID, PMCID, arXiv ID, or title, `scholar-mcp` traverses:

1. **Europe PMC** — Direct JATS XML full-text extraction to clean Markdown.
2. **PubMed Central (PMC)** — NCBI E-utilities JATS XML retrieval to clean Markdown.
3. **Unpaywall** — Open-access PDF discovery and in-memory text extraction (requires email).
4. **arXiv** — Preprint PDF retrieval and in-memory text extraction (only when an arXiv ID is known; arXiv DOIs `10.48550/arXiv.*` are detected automatically).
5. **Configured mirrors** — DOI lookup across the base URLs in `FULLTEXT_MIRRORS`, with mirror failover and in-memory PDF text extraction. Skipped when `FULLTEXT_MIRRORS` is unset.
6. **Abstract Fallback** — PubMed, CrossRef, and arXiv structured abstract and metadata if full text is unavailable.

Accepted identifier formats include `10.xxxx/...` DOIs, `PMID:...`, `PMC...`, arXiv IDs (`arXiv:2305.18290`, `2305.18290v2`, `hep-th/9901001`, arxiv.org abs/pdf URLs), and free-text titles.

### Bot-protected hosts

The Unpaywall and mirror tiers, `download_paper`, and the AAP policy search retry a request that bot protection refuses (HTTP 401, 403, 405 or 202, a Cloudflare challenge on a 403 or 503, or an Anubis or Akamai check page) as other clients before giving up:

1. Safari, through `curl_cffi` TLS impersonation.
2. The Slackbot and iMessage link previewers (approach and User-Agents from [sharp-search](https://github.com/Belluxx/sharp-search), MIT).
3. If one of those met a Cloudflare challenge and `CF_SOLVER_PATH` is set: an attempt to get a clearance from `cf-solve` for the URL the challenge was served at, reused through `curl_cffi`. The attempt is skipped when less than 5 s of the call's budget is left, when the host is rate-limited, or when the URL carries a credential, and it yields nothing when the solver fails or its last page answered 429.

A rate-limit answer (429) never starts the fallback. An identity's 429, or its 500, 502, 503 or 504 with a `Retry-After`, ends the fallback and holds the host back: for the `Retry-After` it gives, at least 1 s after a 429 that gives none, and process-wide when the `Retry-After` is over 60 s. In a live run on 2026-12-08 it recovered the publications.aap.org search, e3s-conferences and BMJ PDFs, and, through the solver, NEJM, Lancet, Wiley, Annals of Allergy and Authorea PDFs in 2-6 s each. JAMA, Hindawi, PMC's proof-of-work page and BVS stayed blocked; BVS keeps its browser tier. Which identity gets through varies by host and day. Set `ENABLE_HTTP_IMPERSONATION=false` to turn the fallback off.

#### Building `cf-solve` (optional)

`cf-solve` comes from [proofofbots/cloudflare-challenge-solver](https://github.com/proofofbots/cloudflare-challenge-solver). That repository is published without a license, so scholar-mcp neither bundles nor downloads it; check its terms before you use it. To build the commit this integration was tested with (needs a Rust toolchain):

```sh
git clone https://github.com/proofofbots/cloudflare-challenge-solver
cd cloudflare-challenge-solver
git checkout 0b945bd23be7e58b98a63042a469407f40f82a1b
cargo build --release
export CF_SOLVER_PATH="$PWD/target/release/cf-solve"
```

A solve costs about 5 s of CPU and 140 MB of memory. At most two run at once per client, and one at a time per host. The clearance cookie is bound to the IP address it was solved from, so run the solver on the same host as scholar-mcp.

---

## Quick Start

### Claude Desktop Configuration

Add to `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or `%APPDATA%\Claude\claude_desktop_config.json` (Windows):

```json
{
  "mcpServers": {
    "scholar": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/gustavokch/scholar-mcp", "scholar-mcp"],
      "env": {
        "UNPAYWALL_EMAIL": "your-email@example.com",
        "PUBMED_EMAIL": "your-email@example.com"
      }
    }
  }
}
```

`scholar-mcp` installs from this repository. The `scholar-mcp` package on PyPI is an unrelated project, so `uvx scholar-mcp` without `--from` runs a different server.

---

## Tools

### 1. `search_papers`
Search academic papers across PubMed, CrossRef, and Semantic Scholar with structured filters, query-aware re-ranking, and evidence-grade / journal-impact / author-authority signals (see [Ranking Signals](#ranking-signals)).

```python
search_papers(
    query="crispr cas9 off target effects",
    source="auto",      # "auto" (PubMed + CrossRef top-up), "pubmed", "crossref", or "s2" (Semantic Scholar)
    num_results=10,     # Max 50
    rerank=True,        # Re-rank with query-aware scoring + impact signals
    year_start=2020,
    year_end=2024,
    author="Doudna J",
    journal="Nature",
)
```

### 2. `get_full_text`
Retrieve full text using the 6-tier waterfall resolver, converted to clean Markdown.

```python
get_full_text(
    identifier="10.1038/s41586-020-2003-7", # DOI, PMID, PMCID, arXiv ID, or Title
    max_chars=50000,                         # Optional token budget cap
    sections=["Methods", "Results"],         # Optional section filter
)
```

### 3. `get_full_text_batch`
Concurrent full-text retrieval for up to 25 papers with bounded concurrency.

```python
get_full_text_batch(
    identifiers=["32000000", "PMC7000000", "10.1038/nature123"]
)
```

### 4. `get_metadata`
Fast metadata and abstract retrieval without executing the full-text waterfall. Responses include OpenAlex-enriched `citation_count`, `oa_url`, and `institutions` fields when available.

```python
get_metadata(identifier="32000000")
```

### 5. `download_paper`
Download the PDF of a paper into the sandboxed download directory.

```python
download_paper(
    identifier="10.1038/s41586-020-2003-7",
    output_path="nature_paper.pdf",
    overwrite=False,
)
```

### 6. `get_references`
Extract bibliography and cited references for an academic paper (via Europe PMC and CrossRef).

```python
get_references(
    identifier="10.1038/s41586-020-2003-7",
    limit=50,  # Max 100
)
```

### 7. `get_citations`
Retrieve forward citations (papers citing this target paper) via Europe PMC, with OpenAlex as fallback (covers non-biomedical literature).

```python
get_citations(
    identifier="10.1038/s41586-020-2003-7",
    limit=50,  # Max 100
)
```

### 8. `get_related_papers`
Retrieve computationally related and similar literature via PubMed E-Link, with Semantic Scholar recommendations as fallback (works from DOI or arXiv ID).

```python
get_related_papers(
    identifier="32000000",
    limit=10,  # Max 25
)
```

### 9. `deep_paper_analysis_prompt` & `@mcp.prompt("deep_paper_analysis")`
Constructs a structured prompt template containing the full text for comprehensive scientific analysis.

```python
deep_paper_analysis_prompt(identifier="10.1038/s41586-020-2003-7")
```

### 10. `check_citations`
Verify each claim is supported by its cited paper (claim-to-source grounding). For every `{"text", "identifier"}` pair, returns a verdict (`SUPPORTED` / `WEAK` / `UNSUPPORTED` / `NOT_FOUND`), a `coverage_score` in `[0, 1]`, the best-matching evidence sentence, and the resolved source title. Max 25 claims per batch; per-claim failures are isolated.

```python
check_citations(
    claims=[
        {"text": "Statins reduce all-cause mortality by 14% in primary prevention.",
         "identifier": "10.1016/S0140-6736(19)32420-1"},
        {"text": "mRNA vaccines confer 95% efficacy against severe COVID-19.",
         "identifier": "PMID:33301246"},
    ],
    deep=False,  # True: fetch full text via the waterfall; False: abstract only
)
```

Verdict thresholds: `coverage >= 0.5` → `SUPPORTED`; `>= 0.15` → `WEAK`; else `UNSUPPORTED`. Source unreachable → `NOT_FOUND`. Thresholds are configurable (see [Configuration Options](#configuration-options)).

---

## Ranking Signals

`search_papers` re-ranks candidates with six signals, each Z-score standardized across the candidate pool, then weighted and summed. The relevance component is **query-aware**: it blends lexical coverage of the search query against title (weighted 2x) and abstract with the source's own `1/sqrt(rank + 1)` position prior.

| Signal | Default weight | Source | Empty-state behavior |
|---|---|---|---|
| `relevance` | 0.30 | title + abstract lexical coverage vs query | requires query text |
| `citations` | 0.20 | OpenAlex batch, Europe PMC, CrossRef fallback | `0` if unresolved |
| `recency` | 0.15 | exponential half-life decay, 7-year half-life | default age 10y if year missing |
| `evidence_grade` | 0.20 | Oxford CEBM-style ladder from PubMed `PublicationType` (1a/1b/2b/3b/4/5) | `0` if not a PubMed hit or no grade matches |
| `journal_impact` | 0.10 | Scimago SJR lookup by ISSN / normalized name | neutral `0.0` when neither ISSN nor name is in the bundled SJR 2025 table |
| `author_authority` | 0.05 | last-author h-index via OpenAlex batch | `0` if author not resolved |

Position prior (`RANKING_POSITION_WEIGHT`, default `0.25`) blends the source ordering into the relevance component — useful for single-source pools (e.g. NCBI Best Match); leave at 0 for merged multi-source pools.

### Evidence grade ladder

Mapped from PubMed `PublicationType` via `classify_evidence_grade`. When a paper carries multiple types the best (lowest-rank) grade wins:

| Grade | Publication types |
|---|---|
| `1a` | meta-analysis, systematic review |
| `1b` | randomized controlled trial |
| `2b` | observational study, comparative study, multicenter study |
| `3b` | case-control studies |
| `4` | case reports |
| `5` | review, editorial, comment, practice guideline |

### Journal impact data (Scimago SJR)

The `journal_impact` signal reads `src/scholar_mcp/data/scimago_sjr.json`, generated from the SCImago Journal Rank 2025 CSV. That file is SCImago's data, licensed for non-commercial use with citation, not under this repository's MIT license. Provenance, citation and refresh steps: [`src/scholar_mcp/data/SOURCES.md`](src/scholar_mcp/data/SOURCES.md).

---

## Medical Tools

`scholar-mcp` includes native medical intelligence tools backed by openFDA, RxNav, WHO Global Health Observatory, ClinicalTrials.gov, PubMed, and AAP clinical guidelines with persistent SQLite caching and cross-source deduplication.

The AAP guideline and Brazilian MoH (BVS) searches and BVS full-text record lookups fall back to a headless browser (`camoufox`) when a plain HTTP request hits a Cloudflare or 403 block. The AAP policy search first tries the HTTP fallback described in [Bot-protected hosts](#bot-protected-hosts). A valid empty BVS lookup reports `not_found`. A failed or malformed browser response, or one cut short by `BRAZIL_FULLTEXT_TIMEOUT_S`, keeps the challenge error (`bvs request failed`, `timeout_phase: "lookup"`) rather than reading as a timeout. At most two BVS browsers run at once, shared by searches and full-text lookups. Further callers queue inside their own budget, and a caller whose wait leaves less than the 20 s floor skips the browser. `camoufox` is a core dependency, so no extra install is needed; the `medical` extra is kept as a no-op alias for older setups. Set `ENABLE_BROWSER_FALLBACK=false` to turn the fallback off. Cochrane is not a browser target: `search_medical_databases` reaches its reviews through the Europe PMC API.

### Medical Tool Suite

| Tool | Source | Description |
|---|---|---|
| `search_drugs` | openFDA | Search drug labels, generic/brand names, active ingredients, and indications. |
| `get_drug_details` | openFDA | Fetch full structured FDA drug label sections by NDC code. |
| `search_pediatric_drugs` | openFDA | Search FDA labels filtered for pediatric indications and dosing. |
| `search_drug_nomenclature` | RxNav | Search standardized RxNorm drug concepts, synonyms, RxCUIs, and UMLS CUIs. |
| `get_health_statistics` | WHO GHO | Query global and country-specific health indicators with synonym expansion. |
| `get_child_health_statistics` | WHO GHO | Retrieve pediatric and infant health metrics from WHO GHO. |
| `search_clinical_guidelines` | PubMed | Search PubMed for clinical practice guidelines with heuristic relevance scoring. Full text for these results is available through `get_full_text` using the returned `doi`, `pmid`, or `pmc_id`. |
| `search_pediatric_guidelines` | Bright Futures / AAP Policy | Search pediatric clinical practice guidelines across AAP sources. |
| `search_aap_guidelines` | Bright Futures & AAP | Concurrent search across AAP Bright Futures and Policy Statements with deduplication. |
| `search_pediatric_literature` | PubMed | Targeted search across 7 premier pediatric medical journals. |
| `search_who_iris_guidelines` | WHO IRIS | Search the WHO Institutional Repository for Information Sharing (DSpace JSON API) in title-prefix or full-text mode. |
| `get_who_iris_full_text` | WHO IRIS | Fetch a WHO IRIS guideline's full text by handle: extracts the primary PDF, falls back to the abstract. Cached 30d (`CACHE_TTL_WHO_IRIS`). |
| `search_brazil_moh_guidelines` | BVS / iAHx & gov.br | Search Brazilian Ministry of Health technical publications (PCDT, CONITEC, manuais, cadernos) via BVS, PCDT guidelines, and "Saúde de A a Z" surveillance manuals from SVSA and guias-e-manuais publication trees. Supported `collection` options: `all` (default), `brisa`, `pcdt`, and `az`. |
| `get_brazil_moh_full_text` | BVS / iAHx | Retrieve full text of a Brazilian MoH document, degrading to its abstract. Cached 30d (`CACHE_TTL_BRAZIL_MOH`). |
| `search_clinical_trials` | ClinicalTrials.gov | Search registered trials. Optional `intervention` and `condition` go to `query.intr` / `query.cond`; with an `intervention`, only trials that give it are kept, unless no fetched trial names it (then all fetched trials are kept). |
| `search_medical_databases` | PubMed, ClinicalTrials.gov, Europe PMC | Cross-database search of PubMed, ClinicalTrials.gov and Europe PMC systematic reviews/meta-analyses with fuzzy deduplication. A review is labelled "Cochrane" only when its journal is a Cochrane title. |
| `search_medical_journals` | PubMed | Search top-tier medical journals (NEJM, JAMA, Lancet, BMJ, Nature Medicine). |
| `get_medical_cache_stats` | SQLite Cache | Retrieve hit/miss metrics and active entry counts from the SQLite cache. |

---

## Configuration Options

All options are configured via environment variables:

| Variable | Default | Description |
|---|---|---|
| `UNPAYWALL_EMAIL` | None | Email address required to enable the Unpaywall tier. |
| `OPENALEX_MAILTO` | Falls back to `UNPAYWALL_EMAIL`/`PUBMED_EMAIL` | Email for the OpenAlex polite pool. |
| `OPENALEX_API_KEY` | None | OpenAlex API key (free). Without one, requests share the per-IP daily budget; with one, they use the key's own budget. |
| `S2_API_KEY` | None | Semantic Scholar API key (raises S2 rate limit from 1 rps to 5 rps). |
| `ENABLE_OPENALEX` | `true` | Master switch for OpenAlex metadata enrichment and citations fallback. |
| `ENABLE_S2` | `true` | Master switch for Semantic Scholar search and recommendations. |
| `PUBMED_EMAIL` | None | Email sent in NCBI and CrossRef polite pool headers. |
| `PUBMED_API_KEY` | None | NCBI API key (raises rate limit from 3 rps to 10 rps). |
| `PUBMED_TOOL` | `ScholarMCP` | Tool identifier sent to NCBI E-utilities. |
| `ENABLE_MIRROR_TIER` | `true` | Master switch for the mirror tier. `false` skips it even when `FULLTEXT_MIRRORS` is set. |
| `FULLTEXT_MIRRORS` | None | Comma-separated mirror base URLs (`http://` or `https://`); the tier requests `<mirror>/<doi>` and extracts the linked PDF. Entries without a scheme and host are dropped with a warning. No list ships with the package, so the tier is skipped until this names at least one valid URL. |
| `PREFER_MIRRORS_OVER_UNPAYWALL` | `false` | When `true` and the mirror tier can run, the Unpaywall tier is skipped. |
| `MIRROR_TIMEOUT_S` | `12.0` | Per-mirror ceiling (seconds) inside the mirror tier. |
| `MIRROR_TIER_TIMEOUT_S` | `20.0` | Whole-tier ceiling (seconds); no new mirror starts once it passes. |
| `SCHOLAR_DOWNLOAD_DIR` | `./downloads` | Root directory sandbox for `download_paper`. |
| `SCHOLAR_MAX_CHARS` | `50000` | Default character limit for full-text responses. |
| `SCHOLAR_TOTAL_BUDGET` | `45` | Total wall-clock budget (seconds) per full-text call. |
| `SCHOLAR_MAX_CONCURRENCY` | `5` | Semaphore limit for concurrent batch requests. |
| `SCHOLAR_CACHE_TTL` | `3600` | Cache time-to-live in seconds for IDs and metadata. |
| `SCHOLAR_TITLE_MATCH_THRESHOLD` | `80.0` | CrossRef minimum score for resolving title queries. |
| `SCHOLAR_CACHE_DB` | `~/.cache/scholar_mcp/cache.db` | Persistent SQLite cache database path. |
| `CACHE_MAX_SIZE` | `1000` | Maximum entries in persistent SQLite cache before LRU eviction. |
| `CACHE_TTL_FDA` | `86400` | openFDA drug label cache TTL in seconds (24h). |
| `CACHE_TTL_PUBMED` | `3600` | Medical PubMed search cache TTL in seconds (1h). |
| `CACHE_TTL_WHO` | `604800` | WHO Global Health Observatory cache TTL in seconds (7d). |
| `CACHE_TTL_RXNORM` | `2592000` | RxNorm drug nomenclature cache TTL in seconds (30d). |
| `CACHE_TTL_GUIDELINES` | `604800` | Clinical practice guidelines cache TTL in seconds (7d). |
| `CACHE_TTL_BRIGHT_FUTURES` | `2592000` | AAP Bright Futures scraping cache TTL in seconds (30d). |
| `CACHE_TTL_AAP_POLICY` | `604800` | AAP Policy statements scraping cache TTL in seconds (7d). |
| `CACHE_TTL_PEDIATRIC_JOURNALS` | `3600` | Pediatric journals literature cache TTL in seconds (1h). |
| `CACHE_TTL_CHILD_HEALTH` | `604800` | WHO child health indicators cache TTL in seconds (7d). |
| `CACHE_TTL_PEDIATRIC_DRUGS` | `86400` | Pediatric drug search cache TTL in seconds (24h). |
| `CACHE_TTL_CLINICAL_TRIALS` | `86400` | ClinicalTrials.gov cache TTL in seconds (24h). |
| `CACHE_TTL_WHO_IRIS` | `2592000` | WHO IRIS guideline search cache TTL in seconds (30d). |
| `CACHE_TTL_BRAZIL_MOH` | `2592000` | Brazilian MoH document cache TTL in seconds (30d). |
| `BRAZIL_STAGE_TIMEOUT_S` | `45.0` | Per-stage ceiling (seconds) for one PCDT/BVS search stage in the Brazilian MoH engine. A degraded BVS host answers successfully only after 37-43 s (measured 2026-10-01; healthy: under 30 s), so a lower value cancels responses that were about to arrive. Each attempt is clamped to the smaller of this and `BRAZIL_REQUEST_TIMEOUT_S`, so both must move together. |
| `BRAZIL_REQUEST_TIMEOUT_S` | `45.0` | Per-attempt read ceiling (seconds) for BVS search requests only, replacing the client-wide `SCHOLAR_REQUEST_TIMEOUT` (default `30`) that every other provider keeps. |
| `BRAZIL_MAX_CONCURRENT` | `2` | BVS search requests in flight at once across every concurrent search. The host limiter paces request starts (1 req/s) but does not bound how many are open while the host holds each for tens of seconds. Identical in-flight requests are shared. |
| `BRAZIL_BREAKER_THRESHOLD` | `2` | Consecutive BVS timeouts/5xx that open the breaker. While open, searches skip BVS and answer from the gov.br catalogs at once (`error_kind` reports the outage). A shield outcome (a 403 or a block-HTML 200) neither trips nor resets it. |
| `BRAZIL_BREAKER_COOLDOWN_S` | `60.0` | How long the BVS breaker stays open. After it, one further failure re-opens it and one success closes it. |
| `BRAZIL_CHAIN_TIMEOUT_S` | `300.0` | Whole-chain ceiling (seconds) for `search_brazil_moh_guidelines`: bounds the PCDT stage, all BVS stages, and the camoufox browser tier together. Keep it at least `2 x BRAZIL_STAGE_TIMEOUT_S + BRAZIL_BROWSER_TIMEOUT_S` so two full-ceiling stages cannot starve the browser tier. `<= 0` disables the bound. |
| `BRAZIL_BROWSER_TIMEOUT_S` | `150.0` | Hard ceiling (seconds) on the BVS camoufox browser fallback, further capped by the remaining search-chain or full-text budget. A Camoufox launch plus page creation took 30-70 s on a loaded machine and the Bunny CDN challenge needs about 12 s more. An effective ceiling below 20 s skips the browser outright. |
| `BRAZIL_FULLTEXT_TIMEOUT_S` | `30.0` | Whole-call ceiling (seconds) for `get_brazil_moh_full_text` network work (record lookup, browser fallback, and PDF fetch), separate from `BRAZIL_CHAIN_TIMEOUT_S`. One deadline covers both phases and bounds retries; no share is reserved for the PDF fetch. At the default, a shield 403 that is not a challenge page spends about 7 s in the retry ladder, which leaves about 23 s for the browser against its 20 s floor. Waiting for one of the two browser slots spends the same 23 s, so with more than two shielded lookups in flight the later ones usually skip the browser. On a slow link the browser is skipped, and a launch plus the ~12 s challenge rarely fits. Shielded lookups need a higher ceiling to recover (the live check for this fallback used 180 s); the browser itself stays capped by `BRAZIL_BROWSER_TIMEOUT_S`. A budget exhausted after the lookup succeeded still returns the abstract, flagged `abstract_fallback`. |
| `ENABLE_BROWSER_FALLBACK` | `true` | Enable the last-resort camoufox (headless anti-detection Firefox) browser fallback for scraping. `ENABLE_PLAYWRIGHT_FALLBACK` still works as a legacy alias. |
| `ENABLE_HTTP_IMPERSONATION` | `true` | Retry requests refused by bot protection as Safari (TLS impersonation), Slackbot and iMessage before any browser tier. Applies to the Unpaywall and mirror tiers, `download_paper` and the AAP policy search. See [Bot-protected hosts](#bot-protected-hosts). |
| `CF_SOLVER_PATH` | None | Path to an operator-built `cf-solve` binary. When set, a Cloudflare challenge the other identities could not pass gets one solve attempt, budget and host pacing permitting; a clearance it yields is reused once. See [Building `cf-solve`](#building-cf-solve-optional). |
| `ENABLE_MEDICAL_TOOLS` | `true` | Master switch for medical MCP tools and persistent cache. |
| `RANKING_ENABLED` | `true` | Master switch for `search_papers` re-ranking. |
| `RANKING_WEIGHT_RELEVANCE` | `0.30` | Weight of the query-aware relevance signal. |
| `RANKING_WEIGHT_CITATIONS` | `0.20` | Weight of the log-scaled citation-count signal. |
| `RANKING_WEIGHT_RECENCY` | `0.15` | Weight of the half-life decayed recency signal. |
| `RANKING_WEIGHT_EVIDENCE_GRADE` | `0.20` | Weight of the Oxford CEBM-style evidence-grade signal. |
| `RANKING_WEIGHT_JOURNAL_IMPACT` | `0.10` | Weight of the Scimago SJR journal-impact signal (neutral `0.0` for journals missing from the bundled table). |
| `RANKING_WEIGHT_AUTHOR_AUTHORITY` | `0.05` | Weight of the last-author h-index authority signal. |
| `RANKING_POSITION_WEIGHT` | `0.25` | Blend of the source `1/sqrt(rank + 1)` position prior into the relevance component. |
| `RANKING_RECENCY_HALF_LIFE_YEARS` | `7.0` | Half-life (years) for the recency decay. |
| `RANKING_CANDIDATE_MULTIPLIER` | `3` | Over-fetch multiplier: candidate pool size = `num_results * multiplier`. |
| `RANKING_MIN_CANDIDATES` | `20` | Minimum candidate pool size before re-ranking. |
| `RANKING_MAX_CANDIDATES` | `50` | Maximum candidate pool size before re-ranking. |
| `RANKING_ENRICHMENT_TIMEOUT` | `1.5` | Wall-clock budget (seconds) for the citation/authority enrichment stage. |
| `CITATION_CHECK_SUPPORTED_THRESHOLD` | `0.5` | Minimum `coverage_score` for `check_citations` to return `SUPPORTED`. |
| `CITATION_CHECK_WEAK_THRESHOLD` | `0.15` | Minimum `coverage_score` for `check_citations` to return `WEAK`; below this is `UNSUPPORTED`. |

---

## Acknowledgments

- PubMed search integration logic ported from [JackKuo666/PubMed-MCP-Server](https://github.com/JackKuo666/PubMed-MCP-Server) (MIT, Copyright (c) 2025 JackKuo666).
- Mirror scraping and failover logic derived from MCP servers by [CyberKrypton](https://github.com/CyberKrypton) and [JackKuo666](https://github.com/JackKuo666).

---

## License

MIT License.
