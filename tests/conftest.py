import httpx
import pytest

from scholar_mcp.config import Settings
from scholar_mcp.utils.http import AsyncHttpClient


@pytest.fixture(autouse=True)
def reset_limiter_registry():
    """Keep the process-global limiter registry out of the next test.

    Buckets created inside a test's own event loop die with that loop, but a
    limiter built without a running loop -- from a worker thread, or from a
    sync helper -- lands in the loopless map and would otherwise carry its
    token level and ``throttled_until`` for the rest of the session.
    ``AsyncHttpClient._limiters`` is a class-level dict shared by every
    client in the process. A limiter created inside a test's own event loop
    keeps its token level and ``throttled_until`` after that loop closes,
    so without this reset a slow test could throttle the next one.
    """
    AsyncHttpClient.reset_limiters()
    yield
    AsyncHttpClient.reset_limiters()


@pytest.fixture(autouse=True)
def refuse_every_identity(monkeypatch):
    """Keep the bot-protection fallback off the network: every identity is refused.

    respx intercepts httpx only, so a mocked 403 on an opted-in request would
    otherwise send curl_cffi to the real host. Tests of the fallback install
    their own fake over this one through ``identities``.
    """

    async def refused(identity, url, headers, timeout, *, before_replay):
        return httpx.Response(403)

    monkeypatch.setattr("scholar_mcp.utils.http.fetch_as", refused)


class FakeIdentities:
    """Stands in for ``fetch_as``: answers per identity name, records every call."""

    def __init__(self, answers, default):
        self.answers = answers
        self.default = default
        self.calls = []

    async def __call__(self, identity, url, headers, timeout, *, before_replay):
        self.calls.append(
            {"identity": identity, "name": identity.name, "url": url,
             "headers": dict(headers or {}), "timeout": timeout}
        )
        answer = self.answers.get(identity.name, self.default)
        if isinstance(answer, Exception):
            raise answer
        # Like fetch_as: a fresh response whose request names the URL it
        # landed on, which is ``url`` unless the answer names another.
        try:
            landed = answer.request.url
        except RuntimeError:
            landed = url
        return httpx.Response(
            answer.status_code,
            headers=answer.headers,
            content=answer.content,
            request=httpx.Request("GET", landed),
        )

    @property
    def tried(self):
        return [call["name"] for call in self.calls]


@pytest.fixture
def identities(monkeypatch):
    """Install a ``FakeIdentities``; ``default`` answers every identity not named."""

    def install(default=None, **answers):
        fake = FakeIdentities(answers, default or httpx.Response(403))
        monkeypatch.setattr("scholar_mcp.utils.http.fetch_as", fake)
        return fake

    return install


@pytest.fixture
async def retrying_client():
    """Client with the production default max_retries so retry behaviour is observable."""
    c = AsyncHttpClient(settings=Settings(), max_retries=4, backoff_base=0.001)
    yield c
    await c.aclose()
