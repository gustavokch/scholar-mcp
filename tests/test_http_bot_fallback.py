"""Opt-in bot-protection fallback on ``AsyncHttpClient.get``/``get_bytes``.

The identities are faked at ``scholar_mcp.utils.http.fetch_as``; the httpx
ladder in front of them is served by respx.
"""

import asyncio
import time

import httpx
import pytest
import respx
from curl_cffi import CurlError

from scholar_mcp.config import Settings
from scholar_mcp.utils.cf_solver import CLEARANCE_IMPERSONATE, Clearance
from scholar_mcp.utils.http import DEFAULT_HOST_RATES, AsyncHttpClient

URL = "https://publisher.example/paper.pdf"
PDF = b"%PDF-x"


def _pdf() -> httpx.Response:
    return httpx.Response(200, content=PDF, headers={"content-type": "application/pdf"})


@pytest.fixture
async def client():
    c = AsyncHttpClient(settings=Settings(), max_retries=1, backoff_base=0.001)
    yield c
    await c.aclose()


@respx.mock
async def test_refused_pdf_is_served_by_first_identity_that_passes(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(403))
    fake = identities(safari=httpx.Response(403), slackbot=_pdf())

    assert await client.get_bytes(URL, bot_fallback=True) == PDF
    assert fake.tried == ["safari", "slackbot"]
    assert client.last_failure is None


@respx.mock
async def test_all_identities_refused_keeps_original_failure(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(403))
    fake = identities(default=httpx.Response(401))

    assert await client.get(URL, bot_fallback=True) is None
    assert client.last_failure.status == 403
    assert fake.tried == ["safari", "slackbot", "imessage"]


@respx.mock
async def test_fallback_needs_opt_in_and_setting(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(403))
    fake = identities(safari=_pdf())
    disabled = AsyncHttpClient(
        settings=Settings(enable_http_impersonation=False), max_retries=1
    )
    try:
        assert await client.get(URL) is None
        assert await disabled.get(URL, bot_fallback=True) is None
    finally:
        await disabled.aclose()
    assert fake.calls == []


@pytest.mark.parametrize("status", [429, 404, 503])
@respx.mock
async def test_rate_limit_not_found_and_outage_never_start_identities(client, identities, status):
    respx.get(URL).mock(return_value=httpx.Response(status))
    fake = identities(safari=_pdf())

    assert await client.get(URL, bot_fallback=True) is None
    assert client.last_failure.status == status
    assert fake.calls == []


@respx.mock
async def test_identity_answer_follows_status_rules(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(403))
    fake = identities(safari=httpx.Response(404), slackbot=_pdf())

    assert await client.get(URL, bot_fallback=True) is None
    assert client.last_failure.status == 404
    assert fake.tried == ["safari"]


@respx.mock
async def test_ok_statuses_refusal(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(403))

    identities(safari=httpx.Response(200, text="page"))
    served = await client.get(URL, ok_statuses={403}, bot_fallback=True)
    assert served.status_code == 200

    identities(default=httpx.Response(401))
    original = await client.get(URL, ok_statuses={403}, bot_fallback=True)
    assert original.status_code == 403


@respx.mock
async def test_curl_error_moves_to_next_identity(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(403))
    fake = identities(safari=CurlError("reset"), slackbot=httpx.Response(200, text="page"))

    resp = await client.get(URL, bot_fallback=True)

    assert resp.status_code == 200
    assert fake.tried == ["safari", "slackbot"]


@respx.mock
async def test_fallback_timeout_clamped_to_deadline(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(403))
    fake = identities()

    await client.get(URL, deadline=time.monotonic() + 2, bot_fallback=True)

    # curl caps a transfer at connect + read, so the pair's sum is the ceiling.
    assert fake.calls
    assert all(sum(call["timeout"]) <= 2 for call in fake.calls)


@respx.mock
async def test_challenge_page_on_200_starts_identities(client, identities):
    respx.get(URL).mock(
        return_value=httpx.Response(200, html='<div id="anubis_version">1.0</div>')
    )
    identities(safari=_pdf())

    assert await client.get_bytes(URL, bot_fallback=True) == PDF


@respx.mock
async def test_caller_headers_and_params_reach_identities(client, identities):
    respx.get(f"{URL}?download=1").mock(return_value=httpx.Response(403))
    fake = identities()

    await client.get(
        URL,
        headers={"Referer": "https://r.example/"},
        params={"download": "1"},
        bot_fallback=True,
    )

    assert fake.calls[0]["url"] == f"{URL}?download=1"
    assert fake.calls[0]["headers"]["Referer"] == "https://r.example/"


CF_PAGE = httpx.Response(403, html="<html><title>Just a moment...</title></html>")
CLEARANCE = Clearance("UA-1", (("cookie", "cf_clearance=abc"), ("accept", "*/*")))


class FakeSolver:
    """Plays CloudflareSolver, asking ``ready`` where the real one launches; a solve lasts ``solve_s``."""

    def __init__(self, clearance, before_launch=None, solve_s=0.0):
        self.result = clearance
        self.before_launch = before_launch
        self.solve_s = solve_s
        self.calls = []
        self.launched = 0
        self.spans = []  # (launched, finished), monotonic

    async def clearance(self, url, wait_s, *, log_url, deadline=None, ready=None):
        self.calls.append((url, wait_s))
        if self.before_launch is not None:
            self.before_launch()
        if ready is not None and not ready():
            return None
        self.launched += 1
        started = time.monotonic()
        await asyncio.sleep(self.solve_s)
        self.spans.append((started, time.monotonic()))
        return self.result


@respx.mock
async def test_cloudflare_refusal_uses_solver_clearance(client, identities):
    respx.get(URL).mock(return_value=CF_PAGE)
    fake = identities(default=CF_PAGE, **{"cf-clearance": _pdf()})
    client.cf_solver = solver = FakeSolver(CLEARANCE)

    assert await client.get_bytes(URL, headers={"Referer": "https://r.example/"}, bot_fallback=True) == PDF

    assert fake.tried == ["safari", "slackbot", "imessage", "cf-clearance"]
    reuse = fake.calls[-1]
    assert reuse["identity"].impersonate == CLEARANCE_IMPERSONATE
    assert reuse["identity"].user_agent == "UA-1"
    assert reuse["headers"]["cookie"] == "cf_clearance=abc"
    assert reuse["headers"]["Referer"] == "https://r.example/"
    assert solver.calls == [(URL, 20.0)]


@respx.mock
async def test_solver_skipped_without_cloudflare_evidence(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(403))
    identities(**{"cf-clearance": _pdf()})
    client.cf_solver = solver = FakeSolver(CLEARANCE)

    assert await client.get(URL, bot_fallback=True) is None
    assert solver.calls == []


@respx.mock
async def test_cloudflare_503_challenge_moves_to_next_identity(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(403))
    fake = identities(
        safari=httpx.Response(503, headers={"cf-mitigated": "challenge"}), slackbot=_pdf()
    )

    assert await client.get_bytes(URL, bot_fallback=True) == PDF
    assert fake.tried == ["safari", "slackbot"]


@respx.mock
async def test_cloudflare_503_challenge_ending_the_ladder_starts_identities(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(503, headers={"cf-mitigated": "challenge"}))
    fake = identities(safari=_pdf())

    assert await client.get_bytes(URL, bot_fallback=True) == PDF
    assert fake.tried == ["safari"]


@respx.mock
async def test_identity_429_after_a_redirect_holds_back_the_host_that_answered(client, identities):
    respx.get(URL).mock(return_value=httpx.Response(403))
    landed = httpx.Request("GET", "https://cdn.example/paper.pdf")
    identities(safari=httpx.Response(429, request=landed))

    assert await client.get(URL, bot_fallback=True) is None

    assert client.is_throttled("cdn.example")
    assert not client.is_throttled("publisher.example")


@pytest.mark.parametrize("retry_after", [None, "120"], ids=["no-header", "beyond-max"])
@respx.mock
async def test_identity_429_ends_fallback_and_backs_host_off(client, identities, retry_after):
    respx.get(URL).mock(return_value=httpx.Response(403))
    headers = {"Retry-After": retry_after} if retry_after else {}
    fake = identities(safari=httpx.Response(429, headers=headers), slackbot=_pdf())

    assert await client.get(URL, bot_fallback=True) is None

    assert fake.tried == ["safari"]
    assert client.last_failure.status == 429
    assert client.is_throttled("publisher.example")


@respx.mock
async def test_identities_skipped_when_host_is_throttled_past_deadline(client, identities):
    def refuse_while_a_sibling_throttles(request):
        client._limiter_for_url(URL).throttle(5.0)
        return httpx.Response(403)

    respx.get(URL).mock(side_effect=refuse_while_a_sibling_throttles)
    fake = identities(safari=_pdf())

    started = time.monotonic()
    assert await client.get(URL, deadline=started + 1, bot_fallback=True) is None

    assert time.monotonic() - started < 1
    assert fake.calls == []
    assert client.last_failure.status == 403


async def test_no_curl_attempt_with_under_a_millisecond_left(client):
    assert client._curl_timeout(30.0, time.monotonic() + 0.0005) is None


@respx.mock
async def test_identities_skipped_when_queued_siblings_push_the_turn_past_the_deadline(
    client, identities
):
    def refuse_while_siblings_queue(request):
        limiter = client._limiter_for_url(URL)
        for _ in range(3):  # siblings' reservations, 0.2 s apart at this host's rate
            limiter._reserve(1.0)
        return httpx.Response(403)

    respx.get(URL).mock(side_effect=refuse_while_siblings_queue)
    fake = identities(safari=_pdf())

    started = time.monotonic()
    assert await client.get(URL, deadline=started + 0.5, bot_fallback=True) is None

    assert time.monotonic() - started < 0.5
    assert fake.calls == []
    assert client.last_failure.status == 403


@respx.mock
async def test_identities_skipped_when_a_sibling_short_circuits_the_host(client, identities):
    def refuse_while_a_sibling_is_told_to_wait(request):
        client._mark_rate_limited("publisher.example", 600.0, 429)
        return httpx.Response(403)

    respx.get(URL).mock(side_effect=refuse_while_a_sibling_is_told_to_wait)
    fake = identities(safari=_pdf())

    assert await client.get(URL, bot_fallback=True) is None

    assert fake.calls == []
    assert client.last_failure.status == 403


@pytest.mark.parametrize(
    "sibling_answer",
    [
        lambda client: client._mark_rate_limited("publisher.example", 600.0, 429),
        lambda client: client._limiter_for_url(URL).throttle(5.0),
    ],
    ids=["short-circuit", "throttle"],
)
@respx.mock
async def test_solver_not_launched_once_a_sibling_holds_the_host_back(
    client, identities, sibling_answer
):
    respx.get(URL).mock(return_value=CF_PAGE)
    fake = identities(default=CF_PAGE, **{"cf-clearance": _pdf()})
    client.cf_solver = solver = FakeSolver(CLEARANCE, before_launch=lambda: sibling_answer(client))

    assert await client.get(URL, bot_fallback=True) is None

    assert solver.calls == [(URL, 20.0)]
    assert solver.launched == 0
    assert "cf-clearance" not in fake.tried
    assert client.last_failure.status == 403


@respx.mock
async def test_solves_for_one_host_run_one_after_another(client, identities, monkeypatch):
    monkeypatch.setitem(DEFAULT_HOST_RATES, "publisher.example", 50.0)  # 20 ms turns, inside one solve
    respx.get(URL).mock(return_value=CF_PAGE)
    identities(default=CF_PAGE, **{"cf-clearance": _pdf()})
    client.cf_solver = solver = FakeSolver(CLEARANCE, solve_s=0.3)

    await asyncio.gather(client.get(URL, bot_fallback=True), client.get(URL, bot_fallback=True))

    (_, first_finished), (second_launched, _) = sorted(solver.spans)
    assert second_launched >= first_finished


@respx.mock
async def test_solve_waiting_on_its_host_past_its_budget_is_skipped(client, identities, monkeypatch):
    monkeypatch.setattr("scholar_mcp.utils.http.SOLVE_MIN_BUDGET_S", 0.1)
    respx.get(URL).mock(return_value=CF_PAGE)
    identities(default=CF_PAGE)
    monkeypatch.setitem(DEFAULT_HOST_RATES, "publisher.example", 50.0)
    client.cf_solver = solver = FakeSolver(CLEARANCE, solve_s=1.0)
    first = asyncio.create_task(client.get(URL, bot_fallback=True))
    while solver.launched == 0:
        await asyncio.sleep(0.01)

    started = time.monotonic()
    assert await client.get(URL, deadline=started + 0.5, bot_fallback=True) is None
    elapsed = time.monotonic() - started
    await first

    assert elapsed < 0.5
    assert solver.launched == 1


@respx.mock
async def test_cloudflare_503_challenge_skips_the_ladder_retries(retrying_client, identities):
    route = respx.get(URL).mock(
        return_value=httpx.Response(503, headers={"cf-mitigated": "challenge"})
    )
    fake = identities(safari=_pdf())

    assert await retrying_client.get_bytes(URL, bot_fallback=True) == PDF

    assert route.call_count == 1
    assert fake.tried == ["safari"]


@pytest.mark.parametrize("retry_after", ["30", "120"], ids=["throttle", "short-circuit"])
@respx.mock
async def test_identity_503_with_retry_after_ends_fallback_and_backs_host_off(
    client, identities, retry_after
):
    respx.get(URL).mock(return_value=httpx.Response(403))
    pause = httpx.Response(503, headers={"cf-mitigated": "challenge", "Retry-After": retry_after})
    fake = identities(safari=pause, slackbot=_pdf())

    assert await client.get(URL, bot_fallback=True) is None

    assert fake.tried == ["safari"]
    assert client.last_failure.status == 503
    assert client.is_throttled("publisher.example")


@respx.mock
async def test_autologin_replay_declined_once_a_sibling_short_circuits_the_host(client, monkeypatch):
    respx.get(URL).mock(return_value=httpx.Response(403))
    replays = []

    async def fetch(identity, url, headers, timeout, *, before_replay):
        client._mark_rate_limited("publisher.example", 120.0, 429)  # a sibling's long Retry-After
        replays.append(await before_replay())
        return httpx.Response(403, request=httpx.Request("GET", url))

    monkeypatch.setattr("scholar_mcp.utils.http.fetch_as", fetch)

    assert await client.get(URL, bot_fallback=True) is None

    assert replays == [False]


@respx.mock
async def test_clearance_from_a_429_is_not_reused_and_backs_host_off(client, identities):
    respx.get(URL).mock(return_value=CF_PAGE)
    fake = identities(default=CF_PAGE, **{"cf-clearance": _pdf()})
    client.cf_solver = FakeSolver(Clearance("UA-1", (("accept", "*/*"),), 429))

    assert await client.get(URL, bot_fallback=True) is None

    assert "cf-clearance" not in fake.tried
    assert client.is_throttled("publisher.example")


@respx.mock
async def test_clearance_from_a_solver_redirect_is_not_reused(client, identities):
    respx.get(URL).mock(return_value=CF_PAGE)
    fake = identities(default=CF_PAGE, **{"cf-clearance": _pdf()})
    client.cf_solver = FakeSolver(Clearance("UA-1", (("cookie", "example=1"),), 301))

    assert await client.get_bytes(URL, bot_fallback=True) is None
    assert "cf-clearance" not in fake.tried
    assert client.last_failure.status == 403


@respx.mock
async def test_solve_and_reuse_go_to_the_host_that_served_the_challenge(client, identities):
    respx.get(URL).mock(return_value=CF_PAGE)
    landed = "https://cdn.example/paper.pdf"
    challenge = httpx.Response(403, html=CF_PAGE.text, request=httpx.Request("GET", landed))
    fake = identities(default=challenge, **{"cf-clearance": _pdf()})
    client.cf_solver = solver = FakeSolver(CLEARANCE)
    headers = {"Authorization": "Bearer t", "Referer": "https://r.example/"}

    assert await client.get_bytes(URL, headers=headers, bot_fallback=True) == PDF

    assert solver.calls == [(landed, 20.0)]
    reuse = fake.calls[-1]
    assert reuse["url"] == landed
    assert "Authorization" not in reuse["headers"]
    assert reuse["headers"]["Referer"] == "https://r.example/"


@respx.mock
async def test_url_carrying_a_credential_is_never_solved(client, identities):
    url = f"{URL}?token=secret"
    respx.get(url).mock(return_value=CF_PAGE)
    identities(default=CF_PAGE)
    client.cf_solver = solver = FakeSolver(CLEARANCE)

    assert await client.get(url, bot_fallback=True) is None

    assert solver.calls == []
