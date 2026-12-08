# Bot-Protection Fallback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When an opted-in request is refused by bot protection, retry it in this order:

1. As Safari (curl_cffi TLS impersonation).
2. As the Slackbot link previewer.
3. As the iMessage link previewer.
4. For a Cloudflare challenge, through a clearance from an operator-built `cf-solve` binary.

All of this happens before any camoufox tier.

**Architecture:**

- `utils/impersonate.py` holds what is borrowed from sharp-search:
  - refusal detection;
  - identities;
  - `fetch_as`, which converts a curl_cffi response to an `httpx.Response`.
- `utils/cf_solver.py` wraps the external binary as a subprocess.
- `AsyncHttpClient.get` and `get_bytes` take `bot_fallback=False`. When it is set, a refused ladder outcome runs the identities, then the solver.
- Four call sites opt in.

**Tech Stack:** Python 3.10, httpx, curl_cffi 0.17, respx, pytest-asyncio, asyncio subprocesses.

**Spec:** `docs/superpowers/specs/2026-12-08-http-impersonation-fallback-design.md`

## Global Constraints

- `curl_cffi>=0.17` in core `dependencies`; `uv.lock` regenerated.
- `REFUSAL_STATUSES = frozenset({202, 401, 403, 405})`, with no 429.
- Identity order:
  1. `safari` (`impersonate="safari"`)
  2. `slackbot`
  3. `imessage`
- The `slackbot` and `imessage` User-Agent strings are copied verbatim from sharp-search `src/fetch.py` `AGENTS`.
- `CLEARANCE_IMPERSONATE = "chrome151_macos"`.
- Solver numbers:
  - `--wait` is `min(20, time left)`.
  - The tier is skipped below 5 s left.
  - The process is killed after `wait_s + 5`.
  - At most 2 solves run concurrently.
- Settings:
  - `enable_http_impersonation` / `ENABLE_HTTP_IMPERSONATION`, default `True`.
  - `cf_solver_path` / `CF_SOLVER_PATH`, default `None`.
- Callers that do not pass `bot_fallback=True` behave exactly as before.
- No test makes a network connection: curl_cffi may reach only a localhost server, and the solver is only a fake script.
- No code from `proofofbots/cloudflare-challenge-solver` is copied: its repo has no license.

## Review Focus

1. **Caller User-Agent.** A User-Agent supplied by the caller (pediatrics sends a Chrome one) must not reach any identity. Tested in Task 1.
2. **Double gzip decoding.** A gzip response must not be decoded twice when converted to `httpx.Response`. Tested in Task 1.
3. **429.** A 429 must never start the identities or the solver. Tested in Task 2.
4. **Solver binary failures.** A solver binary that hangs, is missing, or exits non-zero must cost at most its budget and leave the original outcome in place. Tested in Task 3.
5. **Network isolation.** Existing respx tests that answer 403 must not reach the network through curl_cffi. Handled by the autouse fixture in Task 2.

---

### Task 1: `impersonate` module and dependency

**Files:**
- Modify: `pyproject.toml` (core `dependencies`), `uv.lock`
- Create: `src/scholar_mcp/utils/impersonate.py`
- Test: `tests/utils/test_impersonate.py`

**Interfaces:**
- Produces:
  - `REFUSAL_STATUSES: frozenset[int]`
  - `BOT_CHECK_MARKERS: tuple[bytes, ...]`: `b'id="anubis_version"'` and `b'id="sec-if-cpt-container"'`
  - `@dataclass(frozen=True) class Identity: name: str; impersonate: str | None = None; user_agent: str | None = None`
  - `IDENTITIES: tuple[Identity, ...]`
  - `def is_refusal(resp: httpx.Response) -> bool`: returns True when the status is in `REFUSAL_STATUSES`, or when the response is a 200 with an HTML content-type (or none) whose body holds a `BOT_CHECK_MARKERS` entry
  - `async def fetch_as(identity: Identity, url: str, headers: Mapping[str, str] | None, timeout: tuple[float, float]) -> httpx.Response`, which raises `curl_cffi.CurlError`

- [ ] **Step 1:** Add `"curl_cffi>=0.17"` to the core dependencies, then run `uv lock && uv sync --all-extras`.
- [ ] **Step 2: Write the failing tests.** They use a `ThreadingHTTPServer` on `127.0.0.1:0`, run from a thread fixture.
  - `test_fetch_as_follows_redirect_and_decodes_gzip_once`:
    - `/start` answers 302 to `/page`.
    - `/page` serves gzip HTML with `Content-Encoding: gzip`.
    - Assert `status_code == 200`, `resp.text == HTML`, `str(resp.url).endswith("/page")`, and `"content-encoding" not in resp.headers`.
  - `test_fetch_as_user_agent_comes_from_identity_never_caller`:
    - The call passes `headers={"User-Agent": "Chrome-X", "Referer": "https://r.example/"}`.
    - With safari, the UA received contains `"Safari"` and not `"Chrome-X"`.
    - With slackbot, the UA equals its `user_agent`.
    - The Referer is kept in both cases.
  - `test_is_refusal_classifies_statuses_and_markers`:
    - 403, 401, 202 and 405 give True.
    - 429, 404 and 500 give False.
    - A 200 HTML page with `id="anubis_version"` gives True.
    - A 200 `application/pdf` response whose bytes include the marker gives False.
    - A plain 200 HTML page gives False.
- [ ] **Step 3:** Run `.venv/bin/python -m pytest tests/utils/test_impersonate.py -q`. Expect FAIL, because the module does not exist yet.
- [ ] **Step 4: Implement.**
  - The module docstring credits Belluxx/sharp-search (MIT, `src/fetch.py` "Fallbacks") and says why 429 is excluded.
  - `fetch_as`:
    - opens `async with AsyncSession(impersonate=identity.impersonate)`;
    - drops the caller's UA and sets `identity.user_agent` when present;
    - calls `get(..., allow_redirects=True, timeout=timeout)`;
    - builds `httpx.Response(status, headers=<without content-encoding/content-length/transfer-encoding>, content=r.content, request=httpx.Request("GET", str(r.url)))`.
- [ ] **Step 5:** Run the same file. Expect PASS.
- [ ] **Step 6:** Commit with the message `feat(http): add curl_cffi impersonation identities borrowed from sharp-search`.

### Task 2: `bot_fallback` on `AsyncHttpClient` (identities)

**Files:**
- Modify: `src/scholar_mcp/config.py` (both settings and `load()`), `src/scholar_mcp/utils/http.py` (`get`, `get_bytes`), `tests/conftest.py`
- Test: `tests/test_http_bot_fallback.py`

**Interfaces:**
- Consumes: Task 1. `http.py` imports `fetch_as` by name, and tests patch `scholar_mcp.utils.http.fetch_as`.
- Produces:
  - `Settings.enable_http_impersonation: bool = True`
  - `Settings.cf_solver_path: str | None = None`, read by Task 3
  - `AsyncHttpClient.get(..., bot_fallback: bool = False)`
  - `AsyncHttpClient.get_bytes(..., bot_fallback: bool = False)`
  - a private `AsyncHttpClient._refusal_fallback(...)`, which Task 3 extends

- [ ] **Step 1:** In `tests/conftest.py`, add an autouse fixture that monkeypatches `scholar_mcp.utils.http.fetch_as` with a fake returning `httpx.Response(403)`.
- [ ] **Step 2: Write the failing tests.**
  - Setup:
    - respx serves the httpx leg;
    - a recording fake `fetch_as` is scripted per identity name;
    - the client uses `max_retries=1`.
  - `test_refused_pdf_is_served_by_first_identity_that_passes`:
    - httpx gets 403; the fake answers safari with 403 and slackbot with `%PDF-x`.
    - `get_bytes(url, bot_fallback=True) == b"%PDF-x"`.
    - The identities tried are `["safari", "slackbot"]`, and `last_failure is None`.
  - `test_all_identities_refused_keeps_original_failure`:
    - `get` returns None.
    - `last_failure.status == 403`.
    - All 3 identities were tried.
  - `test_fallback_needs_opt_in_and_setting`: without the flag, nothing is called; with `enable_http_impersonation=False`, nothing is called.
  - `test_rate_limit_and_not_found_never_start_identities`: 429 and 404 do not call the fake.
  - `test_identity_answer_follows_status_rules`:
    - safari answers 404, so `get` returns None and `last_failure.status == 404`.
    - Only safari was tried.
  - `test_ok_statuses_refusal`, with `ok_statuses={403}`:
    - a passing identity gives back its 200 response;
    - when every identity refuses, the original 403 response comes back.
  - `test_curl_error_moves_to_next_identity`: safari raises `curl_cffi.CurlError`, and slackbot's 200 is returned.
  - `test_fallback_timeout_clamped_to_deadline`: with `deadline=time.monotonic() + 2`, the fake receives `timeout[1] <= 2`.
  - `test_challenge_page_on_200_starts_identities`:
    - httpx gets a 200 page with `id="anubis_version"`.
    - safari answers `%PDF-x`, and that is what is returned.
  - `test_caller_headers_reach_identities`: a `Referer` passed to `get` reaches the fake's `headers`.
- [ ] **Step 3:** Run `.venv/bin/python -m pytest tests/test_http_bot_fallback.py -q`. Expect FAIL with an unexpected `bot_fallback` keyword.
- [ ] **Step 4: Implement.**
  - Move the current `get` body unchanged into a private `_get_with_retries`.
  - The new `get` returns its result unless `bot_fallback` and `enable_http_impersonation` are both set.
  - Decide whether the outcome was a refusal:
    - when there is a response, from `is_refusal(resp)`;
    - when `resp` is None, from `last_failure` being kind `"http"` with a status in `REFUSAL_STATUSES`.
  - `_refusal_fallback` tries each identity in turn:
    - `await limiter.acquire()`;
    - stop once the deadline is spent;
    - timeout `(connect_timeout_s, min(attempt_timeout, remaining))`;
    - catch `CurlError`;
    - log at INFO.
  - The first answer that is not a refusal goes through the ok/quiet/`>= 400` rules. Otherwise return the original outcome.
- [ ] **Step 5:** Run that file plus `tests/test_http_retry.py`, `tests/test_http_deadline.py` and `tests/test_http_expected_status_logging.py`. Expect PASS.
- [ ] **Step 6:** Commit with the message `feat(http): retry refused opt-in requests through impersonated identities`.

### Task 3: Cloudflare solver tier

**Files:**
- Create: `src/scholar_mcp/utils/cf_solver.py`
- Modify: `src/scholar_mcp/utils/http.py` (`__init__` builds the solver from `settings.cf_solver_path`; `_refusal_fallback` calls it)
- Test: `tests/utils/test_cf_solver.py`, plus additions to `tests/test_http_bot_fallback.py`

**Interfaces:**
- Consumes: `Identity`, `fetch_as` and `is_refusal` from Task 1; `_refusal_fallback` and `Settings.cf_solver_path` from Task 2.
- Produces:
  - `CLEARANCE_IMPERSONATE: str`
  - `@dataclass(frozen=True) class Clearance: user_agent: str; headers: tuple[tuple[str, str], ...]` (headers exclude the user-agent)
  - `def is_cloudflare_challenge(resp: httpx.Response) -> bool`
  - `class CloudflareSolver: __init__(self, binary: str, max_concurrent: int = 2)` and `async def clearance(self, url: str, wait_s: float) -> Clearance | None`

- [ ] **Step 1: Write the failing tests.** The fake solver is an executable `#!/usr/bin/env python3` script in `tmp_path`. Its behavior is chosen by an environment variable or a file the test writes.
  - `test_clearance_parses_header_lines`:
    - The script prints `user-agent: UA-1`, `cookie: cf_clearance=abc` and `accept: */*`, then exits 0.
    - The result is `Clearance("UA-1", (("cookie", "cf_clearance=abc"), ("accept", "*/*")))`.
    - The script received argv `[url, "--clearance", "--wait", "<int seconds>"]`.
  - `test_clearance_none_on_failure_exit_or_missing_binary`: a non-zero exit gives None; a missing path gives None.
  - `test_clearance_kills_hung_solver`:
    - The script sleeps 60 s, and the call uses `wait_s=0.2`.
    - It returns None within 7 s, and the process is gone.
  - `test_clearance_refuses_non_http_url`:
    - `clearance("file:///etc/passwd", 5)` returns None.
    - The script was never run (it touches a marker file).
  - `test_is_cloudflare_challenge`:
    - 403 with `cf-mitigated: challenge` gives True.
    - 403 with a "Just a moment..." HTML body gives True.
    - 403 with a plain body gives False.
    - 200 with the marker gives False.
  - In `test_http_bot_fallback.py`, with a fake solver object injected on the client:
    - `test_cloudflare_refusal_uses_solver_clearance`:
      - every identity answers 403 with a CF page;
      - the solver returns a `Clearance`;
      - the fake `fetch_as` called with `name == "cf-clearance"`, `impersonate == CLEARANCE_IMPERSONATE`, `user_agent == clearance.user_agent`, and the clearance cookie in its headers returns `%PDF-x`;
      - `get_bytes` returns it.
    - `test_solver_skipped_without_cloudflare_evidence_or_budget`: the solver is not called when the identity 403s are plain, or when less than 5 s of the deadline remain.
- [ ] **Step 2:** Run `.venv/bin/python -m pytest tests/utils/test_cf_solver.py tests/test_http_bot_fallback.py -q`. Expect FAIL.
- [ ] **Step 3: Implement.**
  - `is_cloudflare_challenge` reuses `utils.browser.looks_like_cloudflare_challenge` on a bounded text sample.
  - `clearance`:
    - holds the semaphore;
    - runs `asyncio.create_subprocess_exec(binary, url, "--clearance", "--wait", str(ceil(wait_s)), stdout=PIPE, stderr=PIPE)`;
    - wraps `communicate()` in `asyncio.wait_for(..., wait_s + 5)`;
    - on timeout, kills the process and awaits `wait()`;
    - logs the stderr `summary HTTP ...` line at INFO.
  - `AsyncHttpClient.__init__` sets `self.cf_solver = CloudflareSolver(path) if settings.cf_solver_path else None`.
  - `_refusal_fallback` runs the solver step after the identities, as the spec describes.
  - The module docstring records:
    - the probe;
    - why the profile is `chrome151_macos` (`chrome152_macos` and the `chrome` alias were refused);
    - that the solver's repo has no license, so only the binary is called.
- [ ] **Step 4:** Run the same command. Expect PASS.
- [ ] **Step 5:** Commit with the message `feat(http): use an operator-built cf-solve clearance for Cloudflare challenges`.

### Task 4: Opt the call sites in

**Files:**
- Modify:
  - `src/scholar_mcp/medical/pediatrics.py` (`_scrape_html`)
  - `src/scholar_mcp/providers/unpaywall.py` (`fetch_full_text`)
  - `src/scholar_mcp/resolver.py` (`fetch_pdf_bytes`, the Unpaywall `get_bytes`)
  - `src/scholar_mcp/providers/mirrors.py`: the landing `get` in `_try_mirror`, and the `get_bytes` calls in `_get_pdf_bytes` (not the `Referer` request)
- Test: add to `tests/medical/test_pediatrics.py`, `tests/test_oa_providers.py` and `tests/test_search_providers.py`

**Interfaces:**
- Consumes: `bot_fallback=True` (Task 2), and the conftest guard, which each test overrides with its own fake.

- [ ] **Step 1: Write the failing tests.**
  - `test_search_aap_policy_recovers_refused_page_through_impersonation`:
    - respx answers `AAP_URL` with 403.
    - The fake's safari identity returns an `article.publication-item` titled "AAP Policy Statement on Asthma 2023".
    - The search returns 1 guideline, and `meta.error is False`.
  - `test_unpaywall_refused_pdf_recovered_through_impersonation`:
    - The record points at `https://oa.org/paper.pdf`, which answers 403.
    - The fake's slackbot identity returns `%PDF-…`.
    - The result has `source == "unpaywall"`.
  - `test_mirror_refused_landing_recovered_through_impersonation`:
    - The landing page answers 403.
    - The fake's safari identity returns the iframe HTML.
    - The PDF route answers 200 with `%PDF-…`.
    - `fetch_pdf_bytes` returns the PDF.
- [ ] **Step 2:** Run the three tests. Expect FAIL.
- [ ] **Step 3:** Add `bot_fallback=True` at the listed call sites.
- [ ] **Step 4:** Run `tests/medical/test_pediatrics.py`, `tests/test_oa_providers.py`, `tests/test_search_providers.py` and `tests/test_waterfall_resolver.py`. Expect PASS.
- [ ] **Step 5:** Commit with the message `feat: let AAP scrape, Unpaywall and mirror fetches use the bot-protection fallback`.

### Task 5: Docs and live check

**Files:**
- Modify: `AGENTS.md` (architecture tree and decisions #1 and #7), `README.md` (fallback paragraph, env table, how to build `cf-solve`), `CHANGELOG.md` (Unreleased, Added)

- [ ] **Step 1: Update the docs.**
  - AGENTS #1: curl_cffi is the one exception to the httpx-only rule (opt-in, refused requests only), and the solver runs as an `asyncio` subprocess.
  - AGENTS #7: the fallback order sits inside the HTTP layer, before any camoufox tier.
  - README:
    - the `ENABLE_HTTP_IMPERSONATION` and `CF_SOLVER_PATH` rows;
    - build steps for `cf-solve` at commit `0b945bd23be7e58b98a63042a469407f40f82a1b`, with the license caveat.
  - CHANGELOG: which hosts each tier recovers and which it does not.
- [ ] **Step 2: Live check** (throwaway script, not committed), with network access and `CF_SOLVER_PATH=/tmp/cfsolver/target/release/cf-solve`:
  - `search_aap_policy("bronchiolitis")` returns more than 0 results.
  - `get_bytes(<BMJ PDF>, bot_fallback=True)` and `get_bytes(<NEJM PDF>, bot_fallback=True)` both start with `%PDF-`.
- [ ] **Step 3:** Run the full suite with `.venv/bin/python -m pytest -q`. Expect the baseline 1217 passed plus the new tests.
- [ ] **Step 4:** Commit with the message `docs: document the bot-protection fallback and cf-solve setup`.
