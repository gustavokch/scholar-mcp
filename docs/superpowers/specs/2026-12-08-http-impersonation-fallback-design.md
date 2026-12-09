# Bot-protection fallback for opt-in HTTP fetches: design

## Intent

Some pages and PDFs that scholar-mcp fetches sit behind bot protection and answer plain
`httpx` with a 403. Two outside projects fill the gap before the camoufox tiers, which
cost tens of seconds per launch:

- [Belluxx/sharp-search](https://github.com/Belluxx/sharp-search) (MIT, `src/fetch.py`):
  browserless TLS impersonation and the link-preview User-Agent fallback. Its code is
  borrowed with attribution.
- [proofofbots/cloudflare-challenge-solver](https://github.com/proofofbots/cloudflare-challenge-solver):
  a Rust/V8 solver for Cloudflare's managed challenge. The repo has no license, so none
  of its code is copied. scholar-mcp only calls a `cf-solve` binary that the operator builds
  and points to.

## Evidence (live probes, 2026-12-08, one residential IP)

**Probe 1** covered 51 Unpaywall open-access PDF URLs plus the scholar-mcp sources that
have bot protection. Each URL was tried with six client setups: httpx with the ScholarMCP
User-Agent, httpx with a Chrome User-Agent, curl_cffi impersonating Safari, curl_cffi
impersonating Chrome, the Slackbot User-Agent, and the iMessage User-Agent.

**Probe 2** ran `cf-solve <url> --clearance` (commit `0b945bd`). It then fetched the same
URL with curl_cffi `impersonate="chrome151_macos"` and the header list the solver printed.

| Site | httpx today | Passes with |
|---|---|---|
| publications.aap.org search | 403 | Safari impersonation, 3/3. The page is server-rendered, and the existing `AAP_ITEM_SELECTORS` parse 20 items in about 2 s |
| BMJ PDFs (bmjpaedsopen, adc) | 403 | Slackbot User-Agent; the solver also works (3.9 s) |
| e3s-conferences PDF | 403 | Safari impersonation |
| NEJM, Lancet, Annals of Allergy, Wiley, Authorea PDFs | 403 Cloudflare challenge | solver plus clearance reuse: a real PDF in 2.3-4.8 s |
| Cochrane search, T&F article page | 403 Cloudflare challenge | solver plus reuse: the real page (Cochrane escalated to the checkbox, which the solver clicked) |
| OUP, ScienceDirect | 403 Cloudflare challenge | the solver clears the challenge (the test URLs themselves were 404) |
| JACI PDF | 403 | the solver clears; then a non-Cloudflare 403 (likely paywalled) |
| JAMA PDF | 403 | the solver clears; then Silverchair's own "crawlprevention" page |
| Hindawi | 403 | the solver did not solve it within 25 s |
| BVS (Bunny shield), PMC PDF (proof-of-work page) | 403 / 200 challenge | nothing. These are not Cloudflare challenges. Camoufox stays for BVS |

Points that decide the design:

- **The reuse profile matters.** The clearance was accepted with curl_cffi `chrome146`,
  `chrome151_macos`, `safari` and `firefox`, but refused with `chrome152_macos` and the
  `chrome` alias (Lancet, Annals). The profile is pinned to `chrome151_macos`.
- **The solver does not follow redirects after it solves.** A 30x result is followed by the
  reuse request, which carries the clearance cookie to the same host.
- **sharp-search's Deno/happy-dom solver helps none of the targets.** It runs only on 200
  pages and does not load external scripts. It is not ported.

## Goals

- AAP policy search returns results over HTTP when the host refuses httpx.
- Open-access PDFs behind a refusal that an impersonated identity or a Cloudflare clearance
  gets past are fetched by:
  - the Unpaywall tier
  - `download_paper`
  - the mirror tier (landing page and PDF)

## Non-goals

- BVS, PMC proof-of-work, JAMA crawl prevention, Hindawi.
- A new Cochrane scraper. `MedicalDatabasesEngine` keeps Europe PMC; the solver makes one
  possible later.
- Caching a clearance across calls. Each fetch solves afresh, keeping no state between
  calls, like the camoufox tiers (AGENTS.md #11).
- Vendoring, building or downloading `cf-solve`, since its repo has no license.
- Any behavior change for callers that do not opt in (CrossRef, OpenAlex, NCBI, BVS,
  WHO, FDA, ...).

## Anti-goals

- Changing how failures are classified or logged for callers that did not opt in.
- Sending more requests to a host that answered 429. That host asked us to back off.
- Running the CPU-heavy solver (about 4.6 s CPU and 140 MB per solve, upstream figures)
  unbounded.

## Approaches

| Approach | Trade-off | Status |
|---|---|---|
| **Opt-in** `bot_fallback=True` on `AsyncHttpClient.get`/`get_bytes`, enabled at specific call sites | Narrow blast radius; each new site has to opt in | **Picked by the user** |
| Automatic for every `get()` except BVS | Wider reach; changes the failure paths, logs, and tests of the API callers | Rejected |
| Port sharp-search's whole pipeline, including the Deno solver | Adds Deno and an 80 MB binary; no gain on our targets | Rejected |
| **Solver as an optional external binary** (`CF_SOLVER_PATH`) | The operator builds it; the tier is off until they do | **Picked**: the only lawful shape for an unlicensed repo |
| Vendor or link the solver's code | Not permitted without a license | Rejected |

The user chose to include the link-preview User-Agent fallback (Slackbot, iMessage). BMJ
needs it. The user asked for the Cloudflare solver to be in scope.

## Design

The fallback order for an opted-in request that the httpx ladder ends with a refusal:

```mermaid
flowchart LR
  A[httpx ladder] -->|refusal| B[Safari impersonation]
  B -->|refusal| C[Slackbot UA]
  C -->|refusal| D[iMessage UA]
  D -->|Cloudflare challenge seen and CF_SOLVER_PATH set| E[cf-solve --clearance]
  E --> F[curl_cffi chrome151_macos + clearance headers]
  A -->|anything else| R[caller]
  B & C & D & F -->|not a refusal| R
```

- **`src/scholar_mcp/utils/impersonate.py`** (new; its module docstring credits sharp-search):
  - `REFUSAL_STATUSES = {202, 401, 403, 405}`. This is sharp-search's `REFUSALS` without 429,
    because our retry ladder treats 429 as rate limiting.
  - `BOT_CHECK_MARKERS`: the Anubis and Akamai markers, which those systems serve on a 200.
  - `Identity(name, impersonate, user_agent)` and
    `IDENTITIES = (safari, slackbot, imessage)`. The two User-Agent strings are copied from
    sharp-search.
  - `is_refusal(resp) -> bool`.
  - `fetch_as(identity, url, headers, timeout) -> httpx.Response`:
    - opens a fresh curl_cffi `AsyncSession` for each call;
    - takes the User-Agent from the identity (or from the impersonation profile when the
      identity has none), never the caller's, and keeps the other headers;
    - follows redirects and returns an `httpx.Response` carrying the final URL, with the
      decoding headers removed;
    - raises `curl_cffi.CurlError` on transport failure.
- **`src/scholar_mcp/utils/cf_solver.py`** (new):
  - `is_cloudflare_challenge(resp) -> bool`: a 403 or 503 carrying either
    `cf-mitigated: challenge` or the existing `looks_like_cloudflare_challenge` markers.
  - `CloudflareSolver(binary, max_concurrent=2)`. Its
    `async clearance(url, wait_s) -> Clearance | None` works as follows:
    - It runs `binary <url> --clearance --wait <s>` with
      `asyncio.create_subprocess_exec` (no shell), and only for `http(s)` URLs.
    - It kills the process if it outlives `wait_s` plus a 5 s grace.
    - It parses stdout's `name: value` lines into `Clearance(user_agent, headers)`.
    - A non-zero exit, empty output, a missing binary or a timeout returns `None`.
    - A semaphore caps concurrent solves.
  - `CLEARANCE_IMPERSONATE = "chrome151_macos"`. The module docstring records the
    measurement and that the solver's repo has no license.
- **`AsyncHttpClient.get(..., bot_fallback=False)`** and **`get_bytes(..., bot_fallback=False)`**:
  - The retry ladder runs unchanged first.
  - A refusal (a returned response, or a terminal `last_failure` with an HTTP status in
    `REFUSAL_STATUSES`) starts the identities, in order.
  - When every identity is refused, the solver tier runs if one of their responses was a
    Cloudflare challenge, a solver is configured, and at least 5 s of the deadline are left.
    It reuses the clearance as
    `Identity("cf-clearance", impersonate=CLEARANCE_IMPERSONATE, user_agent=<solver UA>)`.
  - Every attempt acquires the host limiter and is clamped to `deadline` and
    `request_timeout`. The solver's `--wait` is `min(20, time left)`.
  - The first answer that is not a refusal passes through the same status rules as an
    httpx answer (`ok_statuses`, `>= 400` gives `None` plus `last_failure`).
  - Otherwise the caller gets the original outcome.
- **Settings:**
  - `enable_http_impersonation` (`ENABLE_HTTP_IMPERSONATION`, default true) turns the
    whole fallback off.
  - `cf_solver_path` (`CF_SOLVER_PATH`, default unset) enables the solver tier.
- **Call sites:**
  - `PediatricsEngine._scrape_html`
  - `UnpaywallProvider.fetch_full_text`
  - `WaterfallResolver.fetch_pdf_bytes` (the Unpaywall URL)
  - `MirrorProvider._try_mirror` (landing page)
  - `MirrorProvider._get_pdf_bytes` (the request without a `Referer` only: a `Referer`
    refusal already gets a plain retry without the header, which then opts in, so the
    fallback runs once per PDF)
- **Dependency:** `curl_cffi>=0.17` becomes a core dependency. AGENTS.md decision #1 names it
  as the one exception to the httpx-only rule. The README explains how to build `cf-solve`
  at a pinned commit and states the licence caveat.
- **Tests:**
  - An autouse fixture keeps every test off the network: every identity refuses unless a
    test installs its own fake.
  - The solver is exercised with a fake executable script written to `tmp_path`.

## Left to the builder

Log wording, test names, and internal helper names.
