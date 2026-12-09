import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


@dataclass
class Settings:
    pubmed_api_key: str | None = None
    pubmed_email: str | None = None
    pubmed_tool: str | None = "ScholarMCP"
    unpaywall_email: str | None = None
    s2_api_key: str | None = None
    openalex_email: str | None = None
    openalex_api_key: str | None = None
    enable_openalex: bool = True
    enable_s2: bool = True
    enable_mirror_tier: bool = True
    prefer_mirrors_over_unpaywall: bool = False
    fulltext_mirrors: list[str] = field(default_factory=list)
    request_timeout: int = 30
    # Connect-phase bound, applied client-wide. A connect is a handshake
    # carrying no payload: measured healthy hosts complete one in 0.01-0.18 s,
    # so a host that will not accept a socket within seconds is, against a
    # 30 s budget, equivalent to unreachable -- and the retry ladder can still
    # retry it, which lowering request_timeout would not allow. Without this,
    # one hopeless connect consumes the whole request budget (measured: a dead
    # INCA host burned 30 s of a 30 s full-text ceiling in a single connect).
    # Read/write/pool keep request_timeout.
    connect_timeout_s: float = 5.0
    total_budget_seconds: int = 45
    max_concurrency: int = 5
    cache_size: int = 500
    cache_ttl_seconds: int = 3600
    # Negative-cache TTL for a failed idconv enrichment: short enough that a
    # transient NCBI outage recovers on the next call after it, long enough
    # that a failing upstream is not re-hammered on every resolve.
    cache_ttl_idmap_failure: int = 60
    max_chars: int = 50_000
    title_match_threshold: float = 80.0
    download_dir: Path = field(default_factory=lambda: Path("./downloads"))
    ranking_enabled: bool = True
    ranking_weight_relevance: float = 0.30
    ranking_weight_citations: float = 0.20
    ranking_weight_recency: float = 0.15
    ranking_weight_evidence_grade: float = 0.20
    ranking_weight_journal_impact: float = 0.10
    ranking_weight_author_authority: float = 0.05
    ranking_position_weight: float = 0.25
    ranking_recency_half_life_years: float = 7.0
    ranking_candidate_multiplier: int = 3
    ranking_min_candidates: int = 20
    ranking_max_candidates: int = 50
    ranking_enrichment_timeout: float = 1.5
    citation_check_supported_threshold: float = 0.5
    citation_check_weak_threshold: float = 0.15
    # Medical subsystem and persistent SQLite cache settings
    cache_db_path: Path = field(
        default_factory=lambda: Path("~/.cache/scholar_mcp/cache.db").expanduser()
    )
    cache_max_entries: int = 1000
    cache_ttl_fda: int = 86400
    cache_ttl_pubmed: int = 3600
    cache_ttl_who: int = 604800
    cache_ttl_rxnorm: int = 2592000
    cache_ttl_guidelines: int = 604800
    cache_ttl_bright_futures: int = 2592000
    cache_ttl_aap_policy: int = 604800
    cache_ttl_pediatric_journals: int = 3600
    cache_ttl_child_health: int = 604800
    cache_ttl_pediatric_drugs: int = 86400
    cache_ttl_clinical_trials: int = 86400
    cache_ttl_who_iris: int = 2592000
    cache_ttl_brazil_moh: int = 2592000
    # Per-stage ceiling for BrazilMoHEngine: PCDT plus up to three BVS stages
    # (strict title AND, title OR, all-field OR) run sequentially, and callers
    # wrap the whole chain in their own hard timeout. The ceiling must clear
    # one real BVS response. Measured 2026-10-01 against a degraded host, the
    # successful responses took 37-43 s (earlier: 19-27.9 s), the rest were
    # 502s or read timeouts, so 30 s cancelled answers that were about to
    # arrive. 45 s clears them; the stage count was cut so that the chain
    # budget below still holds two full stages.
    #
    # This ceiling also bounds the 5xx retry ladder underneath it: the stage
    # passes its own deadline into ``AsyncHttpClient.get``, so the ladder
    # declines a retry whose backoff plus measured attempt cost would land past
    # it. In a degraded window that means the stage ends holding the host's real
    # response, and the caller classifies on the 504 instead of on a
    # cancellation. The ladder therefore never needs this value raised to fit a
    # full ``max_retries`` run, which would starve the remaining stages.
    #
    # Each attempt is clamped to min(brazil_request_timeout_s, budget left), so
    # raising this ceiling past brazil_request_timeout_s changes nothing unless
    # that rises too.
    brazil_stage_timeout_s: float = 45.0
    # Per-attempt read ceiling for BVS search requests, replacing
    # ``request_timeout`` (30 s, shared by every provider) for this host only.
    brazil_request_timeout_s: float = 45.0
    # BVS requests in flight at once across every concurrent search. The host
    # limiter paces request starts (1 req/s) but does not bound how many are
    # open while the host holds each for tens of seconds.
    brazil_max_concurrent: int = 2
    # Consecutive BVS timeouts/5xx that open the breaker, and how long it stays
    # open. While open, searches skip BVS and are served from the gov.br
    # catalogs immediately instead of each paying a full stage budget.
    brazil_breaker_threshold: int = 2
    brazil_breaker_cooldown_s: float = 60.0
    # Whole-chain ceiling for BrazilMoHEngine. Both the HTTP stages and the
    # browser tier enforce it directly -- stages receive min(brazil_stage_timeout_s,
    # chain budget left), and the browser tier receives min(brazil_browser_timeout_s,
    # chain budget left). PCDT plus BVS stages cannot exceed this bound.
    # 300 s keeps two full-ceiling stages (2 x 45 s) from starving the camoufox
    # tier (150 s) that follows them. <= 0 disables the bound.
    brazil_chain_timeout_s: float = 300.0
    # Per-mirror ceiling inside the mirror tier: without it one slow mirror
    # burns the whole waterfall budget before the next mirror is tried.
    mirror_timeout_s: float = 12.0
    # Whole-tier ceiling for the mirror loop: each configured mirror may take
    # mirror_timeout_s, so 4 mirrors would already be 48 s against the 45 s
    # total_budget_seconds the waterfall enforces.
    # The loop stops starting new mirrors once the tier deadline passes.
    mirror_tier_timeout_s: float = 20.0
    enable_browser_fallback: bool = True
    # Opted-in requests that bot protection refuses are retried as other
    # clients (utils/impersonate.py) before any camoufox tier.
    enable_http_impersonation: bool = True
    # Operator-built cf-solve binary (utils/cf_solver.py); unset leaves
    # Cloudflare challenges to the browser tiers.
    cf_solver_path: str | None = None
    # BVS-specific gate for the camoufox tier in brazil_moh, independent of
    # the pediatrics scrapers. pesquisa.bvsalud.org 403s plain HTTP clients
    # behind a Bunny CDN shield; the browser tier is the last-resort answer.
    brazil_browser_fallback: bool = True
    # Hard ceiling on the BVS browser tier. It is the last stage of an already
    # staged chain, so the effective ceiling is the smaller of this and the
    # chain budget still left when the tier starts (see _browser_ceiling).
    # 150 s because a camoufox launch plus page creation took 30-70 s on a
    # loaded machine, and the Bunny CDN challenge needs about 12 s more on
    # pesquisa.bvsalud.org; 45 s cut off legitimate searches.
    brazil_browser_timeout_s: float = 150.0
    # Whole-call ceiling for get_brazil_moh_full_text network work (record
    # lookup plus PDF fetch). Published alongside brazil_chain_timeout_s so
    # the caller honors two ceilings instead of one blanket timeout: the
    # search chain (stages + browser tier) and one document fetch are
    # different budgets, and the 150 s browser tier must never be served
    # into a 20 s blanket and read as a backend failure.
    brazil_fulltext_timeout_s: float = 30.0
    # Byte cap on a fetched PDF before it is handed to pypdf. The parse runs
    # in a thread (see AGENTS.md §1): an abandoned thread keeps burning CPU
    # until the parser returns, and this cap is the only bound on that cost.
    # Default measured 2026-09-24 against the bundled catalogs: the largest
    # real document is 30.5 MB (AZ catalog), PCDT tops out at 8.2 MB. The cap
    # must admit every document the corpus contains, so it cannot silently
    # regress a fetch that works today. <= 0 disables.
    brazil_pdf_max_bytes: int = 40_000_000
    enable_medical_tools: bool = True

    @property
    def ncbi_rate_limit(self) -> float:
        """NCBI E-utilities requests per second: 9.0 with an API key, 2.8 without."""
        return 9.0 if self.pubmed_api_key else 2.8

    def mirror_tier_skip_reason(self) -> str | None:
        """Why the mirror tier cannot run, or None when it can. The one rule
        behind the waterfall's skip record, the Unpaywall preference and the
        download path; the preference flag cannot override it."""
        if not self.enable_mirror_tier:
            return "ENABLE_MIRROR_TIER is False"
        if not self.fulltext_mirrors:
            return "FULLTEXT_MIRRORS has no http(s) URL"
        return None

    def mirror_tier_enabled(self) -> bool:
        return self.mirror_tier_skip_reason() is None

    def unpaywall_configured(self) -> bool:
        return bool(self.unpaywall_email)

    @classmethod
    def load(cls) -> "Settings":
        def _bool(val: str | None, default: bool) -> bool:
            if val is None:
                return default
            return val.strip().lower() in ("1", "true", "yes", "on")

        def _env(name: str) -> str | None:
            """Env value as a stripped string, or None when unset/blank."""
            return (os.getenv(name) or "").strip() or None

        def _float_env(name: str, default: float) -> float:
            raw = os.getenv(name)
            if raw is None or not raw.strip():
                return default
            try:
                return float(raw)
            except (TypeError, ValueError):
                logger.warning(
                    "invalid %s=%r, falling back to %s", name, raw, default
                )
                return default

        def _int_env(name: str, default: int) -> int:
            raw = os.getenv(name)
            if raw is None or not raw.strip():
                return default
            try:
                return int(raw)
            except (TypeError, ValueError):
                logger.warning(
                    "invalid %s=%r, falling back to %s", name, raw, default
                )
                return default

        # Only an http(s) URL with a host can be requested. Anything else would
        # still count as configured: the tier would run, fail every request,
        # and PREFER_MIRRORS_OVER_UNPAYWALL would drop Unpaywall for nothing.
        mirrors: list[str] = []
        for entry in (os.getenv("FULLTEXT_MIRRORS") or "").split(","):
            entry = entry.strip()
            if not entry:
                continue
            parts = urlsplit(entry)
            if parts.scheme in ("http", "https") and parts.netloc:
                mirrors.append(entry)
            else:
                logger.warning(
                    "ignoring FULLTEXT_MIRRORS entry %r: not an http(s) URL with a host",
                    entry,
                )

        # NCBI_API_KEY is the name NCBI itself documents, so accept it as an
        # alias. All values go through _env: a key of spaces is a
        # misconfiguration, and unstripped it would both beat a good alias and
        # reach E-utilities as "api_key=+".
        ncbi_key = next(
            (value for name in ("PUBMED_API_KEY", "NCBI_API_KEY") if (value := _env(name))),
            None,
        )

        pubmed_email = _env("PUBMED_EMAIL")
        unpaywall_email = _env("UNPAYWALL_EMAIL") or pubmed_email

        return cls(
            pubmed_api_key=ncbi_key,
            pubmed_email=pubmed_email,
            pubmed_tool="ScholarMCP" if os.getenv("PUBMED_TOOL") is None else _env("PUBMED_TOOL"),
            unpaywall_email=unpaywall_email,
            s2_api_key=_env("S2_API_KEY"),
            openalex_email=_env("OPENALEX_MAILTO") or unpaywall_email,
            openalex_api_key=_env("OPENALEX_API_KEY"),
            enable_openalex=_bool(os.getenv("ENABLE_OPENALEX"), True),
            enable_s2=_bool(os.getenv("ENABLE_S2"), True),
            enable_mirror_tier=_bool(os.getenv("ENABLE_MIRROR_TIER"), True),
            prefer_mirrors_over_unpaywall=_bool(
                os.getenv("PREFER_MIRRORS_OVER_UNPAYWALL"), False
            ),
            fulltext_mirrors=mirrors,
            request_timeout=_int_env("SCHOLAR_REQUEST_TIMEOUT", 30),
            connect_timeout_s=_float_env("CONNECT_TIMEOUT_S", 5.0),
            total_budget_seconds=_int_env("SCHOLAR_TOTAL_BUDGET", 45),
            max_concurrency=_int_env("SCHOLAR_MAX_CONCURRENCY", 5),
            cache_size=_int_env("SCHOLAR_CACHE_SIZE", 500),
            cache_ttl_seconds=_int_env("SCHOLAR_CACHE_TTL", 3600),
            cache_ttl_idmap_failure=_int_env("CACHE_TTL_IDMAP_FAILURE", 60),
            max_chars=_int_env("SCHOLAR_MAX_CHARS", 50000),
            title_match_threshold=_float_env("SCHOLAR_TITLE_MATCH_THRESHOLD", 80.0),
            download_dir=Path(os.getenv("SCHOLAR_DOWNLOAD_DIR", "./downloads")),
            ranking_enabled=_bool(os.getenv("RANKING_ENABLED"), True),
            ranking_weight_relevance=_float_env("RANKING_WEIGHT_RELEVANCE", 0.30),
            ranking_weight_citations=_float_env("RANKING_WEIGHT_CITATIONS", 0.20),
            ranking_weight_recency=_float_env("RANKING_WEIGHT_RECENCY", 0.15),
            ranking_weight_evidence_grade=_float_env("RANKING_WEIGHT_EVIDENCE_GRADE", 0.20),
            ranking_weight_journal_impact=_float_env("RANKING_WEIGHT_JOURNAL_IMPACT", 0.10),
            ranking_weight_author_authority=_float_env(
                "RANKING_WEIGHT_AUTHOR_AUTHORITY", 0.05
            ),
            ranking_position_weight=_float_env("RANKING_POSITION_WEIGHT", 0.25),
            ranking_recency_half_life_years=_float_env(
                "RANKING_RECENCY_HALF_LIFE_YEARS", 7.0
            ),
            ranking_candidate_multiplier=_int_env("RANKING_CANDIDATE_MULTIPLIER", 3),
            ranking_min_candidates=_int_env("RANKING_MIN_CANDIDATES", 20),
            ranking_max_candidates=_int_env("RANKING_MAX_CANDIDATES", 50),
            ranking_enrichment_timeout=_float_env("RANKING_ENRICHMENT_TIMEOUT", 1.5),
            citation_check_supported_threshold=_float_env(
                "CITATION_CHECK_SUPPORTED_THRESHOLD", 0.5
            ),
            citation_check_weak_threshold=_float_env("CITATION_CHECK_WEAK_THRESHOLD", 0.15),
            cache_db_path=Path(
                os.getenv("SCHOLAR_CACHE_DB", "~/.cache/scholar_mcp/cache.db")
            ).expanduser(),
            cache_max_entries=_int_env("CACHE_MAX_SIZE", 1000),
            cache_ttl_fda=_int_env("CACHE_TTL_FDA", 86400),
            cache_ttl_pubmed=_int_env("CACHE_TTL_PUBMED", 3600),
            cache_ttl_who=_int_env("CACHE_TTL_WHO", 604800),
            cache_ttl_rxnorm=_int_env("CACHE_TTL_RXNORM", 2592000),
            cache_ttl_guidelines=_int_env("CACHE_TTL_GUIDELINES", 604800),
            cache_ttl_bright_futures=_int_env("CACHE_TTL_BRIGHT_FUTURES", 2592000),
            cache_ttl_aap_policy=_int_env("CACHE_TTL_AAP_POLICY", 604800),
            cache_ttl_pediatric_journals=_int_env("CACHE_TTL_PEDIATRIC_JOURNALS", 3600),
            cache_ttl_child_health=_int_env("CACHE_TTL_CHILD_HEALTH", 604800),
            cache_ttl_pediatric_drugs=_int_env("CACHE_TTL_PEDIATRIC_DRUGS", 86400),
            cache_ttl_clinical_trials=_int_env("CACHE_TTL_CLINICAL_TRIALS", 86400),
            cache_ttl_who_iris=_int_env("CACHE_TTL_WHO_IRIS", 2592000),
            cache_ttl_brazil_moh=_int_env("CACHE_TTL_BRAZIL_MOH", 2592000),
            brazil_stage_timeout_s=_float_env("BRAZIL_STAGE_TIMEOUT_S", 45.0),
            brazil_request_timeout_s=_float_env("BRAZIL_REQUEST_TIMEOUT_S", 45.0),
            brazil_max_concurrent=_int_env("BRAZIL_MAX_CONCURRENT", 2),
            brazil_breaker_threshold=_int_env("BRAZIL_BREAKER_THRESHOLD", 2),
            brazil_breaker_cooldown_s=_float_env("BRAZIL_BREAKER_COOLDOWN_S", 60.0),
            brazil_chain_timeout_s=_float_env("BRAZIL_CHAIN_TIMEOUT_S", 300.0),
            mirror_timeout_s=_float_env("MIRROR_TIMEOUT_S", 12.0),
            mirror_tier_timeout_s=_float_env("MIRROR_TIER_TIMEOUT_S", 20.0),
            brazil_browser_fallback=_bool(os.getenv("BRAZIL_BROWSER_FALLBACK"), True),
            brazil_browser_timeout_s=_float_env("BRAZIL_BROWSER_TIMEOUT_S", 150.0),
            brazil_fulltext_timeout_s=_float_env("BRAZIL_FULLTEXT_TIMEOUT_S", 30.0),
            brazil_pdf_max_bytes=_int_env("BRAZIL_PDF_MAX_BYTES", 40_000_000),
            enable_browser_fallback=_bool(
                os.getenv("ENABLE_BROWSER_FALLBACK")
                or os.getenv("ENABLE_PLAYWRIGHT_FALLBACK"),
                True,
            ),
            enable_http_impersonation=_bool(os.getenv("ENABLE_HTTP_IMPERSONATION"), True),
            cf_solver_path=_env("CF_SOLVER_PATH"),
            enable_medical_tools=_bool(os.getenv("ENABLE_MEDICAL_TOOLS"), True),
        )
