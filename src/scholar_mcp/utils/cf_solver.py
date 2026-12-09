"""Cloudflare clearance from an operator-built ``cf-solve`` binary.

``cf-solve`` comes from proofofbots/cloudflare-challenge-solver, a repository
published without a license, so none of its code is copied here: the operator
builds it and names it in ``CF_SOLVER_PATH``, and this module only runs it.
``cf-solve <url> --clearance`` solves the challenge and prints the request
headers to reuse, one ``name: value`` per line, cookie and User-Agent included.

Reusing them depends on the TLS profile (probe, 2026-12-08, commit 0b945bd):
curl_cffi ``chrome146``, ``chrome151_macos``, ``safari`` and ``firefox`` were
let through, while ``chrome152_macos`` and the ``chrome`` alias were refused
on Lancet and Annals of Allergy. Hence the pinned profile below.
"""

import asyncio
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from scholar_mcp.utils.browser import looks_like_cloudflare_challenge

logger = logging.getLogger(__name__)

CLEARANCE_IMPERSONATE = "chrome151_macos"

# Longest solve the client asks for, and the least deadline worth starting one in.
SOLVE_MAX_WAIT_S = 20.0
SOLVE_MIN_BUDGET_S = 5.0

# How long past its own --wait a solver may run before it is killed.
KILL_GRACE_S = 5.0

# A challenge page states itself in its <head>; the cap keeps a large error page cheap.
_SAMPLE_BYTES = 65536

# The one stderr line logged, and only its numbers: the solver's other
# diagnostics quote cut-off prefixes of the URL, which may carry a token.
_SUMMARY = re.compile(rb"^summary HTTP (\d{3}) after (\d+) ms", re.MULTILINE)


def _summary(stderr: bytes) -> tuple[str, int | None]:
    """The solver's summary for the log, and the HTTP status its last page answered with."""
    match = _SUMMARY.search(stderr)
    if match is None:
        return "no summary", None
    return f"HTTP {match[1].decode()} after {match[2].decode()} ms", int(match[1])


@dataclass(frozen=True)
class Clearance:
    user_agent: str
    headers: tuple[tuple[str, str], ...]  # every header to resend except the User-Agent
    # The status the solver's last page answered with. cf-solve exits 0 on any
    # page that is no challenge, a 429 included, so a clearance can come from one.
    status: int | None = None


def is_cloudflare_challenge(resp: httpx.Response) -> bool:
    """True for a 403/503 that is Cloudflare's challenge rather than a plain refusal."""
    if resp.status_code not in (403, 503):
        return False
    if resp.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    sample = resp.content[:_SAMPLE_BYTES].decode("utf-8", errors="replace")
    return looks_like_cloudflare_challenge(sample)


class CloudflareSolver:
    """Runs ``cf-solve`` as a subprocess, at most ``max_concurrent`` at a time.

    Each solve costs about 4.6 s of CPU and 140 MB (upstream figures), so the
    cap protects the host the server runs on.
    """

    def __init__(self, binary: str, max_concurrent: int = 2) -> None:
        self.binary = binary
        self._slots = asyncio.Semaphore(max_concurrent)

    async def clearance(
        self,
        url: str,
        wait_s: float,
        *,
        log_url: str,
        deadline: float | None = None,
        ready: Callable[[], bool] | None = None,
    ) -> Clearance | None:
        """Solve ``url``'s challenge; None when the solver fails, hangs, prints nothing or is skipped.

        A clearance carries the status the solver's last page answered with,
        so the caller can tell a 429 from a cleared challenge.

        The whole call, the wait for a free slot included, ends after ``wait_s``
        plus ``KILL_GRACE_S``, or at ``deadline`` (a ``time.monotonic()`` value)
        when that comes first; a solver still running then is killed. A solve
        that cannot have ``SOLVE_MIN_BUDGET_S`` of that is never launched.
        ``ready()`` is asked in the slot, right before launch, and its False
        skips the solve; it must not wait, since the slot is shared by every
        host. Logs show ``log_url`` in place of ``url``, which may carry a
        token.
        """
        if urlsplit(url).scheme not in ("http", "https"):
            return None
        now = time.monotonic()
        ends = now + wait_s + KILL_GRACE_S
        if deadline is not None:
            ends = min(ends, deadline)
        budget = ends - now
        if budget < SOLVE_MIN_BUDGET_S:
            logger.info("cf-solve for %s skipped: %.1fs left", log_url, budget)
            return None
        try:
            ran = await asyncio.wait_for(self._run(url, wait_s, ends, log_url, ready), budget)
        except TimeoutError:
            logger.info("cf-solve for %s gave no answer within %.1fs and was stopped", log_url, budget)
            return None
        if ran is None:
            return None
        returncode, stdout, stderr = ran
        summary, status = _summary(stderr)
        if returncode != 0:
            logger.info("cf-solve for %s exited %d (%s)", log_url, returncode, summary)
            return None
        user_agent = ""
        headers: list[tuple[str, str]] = []
        for line in stdout.decode(errors="replace").splitlines():
            name, sep, value = line.partition(": ")
            if not sep:
                continue
            if name.lower() == "user-agent":
                user_agent = value
            else:
                headers.append((name, value))
        if not user_agent or not headers:
            logger.info("cf-solve for %s printed no clearance (%s)", log_url, summary)
            return None
        logger.info("cf-solve for %s: %s", log_url, summary)
        return Clearance(user_agent, tuple(headers), status)

    async def _run(
        self,
        url: str,
        wait_s: float,
        ends: float,
        log_url: str,
        ready: Callable[[], bool] | None,
    ) -> tuple[int, bytes, bytes] | None:
        """One solve in a free slot that ends by ``ends``: (exit status, stdout, stderr), or None when it never ran."""
        async with self._slots:
            if ready is not None and not ready():
                return None
            left = ends - time.monotonic()
            if left < SOLVE_MIN_BUDGET_S:
                logger.info("cf-solve for %s skipped: %.1fs left after waiting for a slot", log_url, left)
                return None
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.binary,
                    url,
                    "--clearance",
                    "--wait",
                    str(math.ceil(min(wait_s, left))),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError as exc:
                logger.warning("cf-solve %s could not start: %s", self.binary, exc)
                return None
            try:
                stdout, stderr = await proc.communicate()
            finally:
                # Also reached when the budget runs out or the caller is
                # cancelled: never leave a solver running.
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        return proc.returncode, stdout, stderr
