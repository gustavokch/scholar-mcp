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

from __future__ import annotations

import asyncio
import logging
import math
import time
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


@dataclass(frozen=True)
class Clearance:
    user_agent: str
    headers: tuple[tuple[str, str], ...]  # every header to resend except the User-Agent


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
        self, url: str, wait_s: float, *, log_url: str, deadline: float | None = None
    ) -> Clearance | None:
        """Solve ``url``'s challenge; None when the solver fails, hangs or prints nothing.

        The whole call, the wait for a free slot included, ends after ``wait_s``
        plus ``KILL_GRACE_S``, or at ``deadline`` (a ``time.monotonic()`` value)
        when that comes first; a solver still running then is killed. Logs show
        ``log_url`` in place of ``url``, which may carry a token.
        """
        if urlsplit(url).scheme not in ("http", "https"):
            return None
        budget = wait_s + KILL_GRACE_S
        if deadline is not None:
            budget = min(budget, deadline - time.monotonic())
        try:
            ran = await asyncio.wait_for(self._run(url, wait_s, budget, log_url), budget)
        except asyncio.TimeoutError:
            logger.info("cf-solve for %s gave no answer within %.1fs and was stopped", log_url, budget)
            return None
        if ran is None:
            return None
        returncode, stdout, stderr = ran
        # The solver may echo its URL.
        report = stderr.decode(errors="replace").replace(url, log_url)
        summary = next((line for line in report.splitlines() if line.startswith("summary HTTP")), "")
        if returncode != 0:
            logger.info("cf-solve for %s exited %d: %s", log_url, returncode, summary or report[-300:])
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
            logger.info("cf-solve for %s printed no clearance: %s", log_url, summary)
            return None
        logger.info("cf-solve for %s: %s", log_url, summary)
        return Clearance(user_agent, tuple(headers))

    async def _run(
        self, url: str, wait_s: float, budget: float, log_url: str
    ) -> tuple[int, bytes, bytes] | None:
        """One solve in a free slot: (exit status, stdout, stderr), or None when it never ran."""
        started = time.monotonic()
        # Only a caller that had to wait re-checks the floor: one that took a
        # free slot spent nothing of the budget the client already checked.
        queued = self._slots.locked()
        async with self._slots:
            left = budget - (time.monotonic() - started)
            if queued and left < SOLVE_MIN_BUDGET_S:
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
