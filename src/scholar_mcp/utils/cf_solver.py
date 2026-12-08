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

    async def clearance(self, url: str, wait_s: float) -> Clearance | None:
        """Solve ``url``'s challenge; None when the solver fails, hangs or prints nothing."""
        if urlsplit(url).scheme not in ("http", "https"):
            return None
        async with self._slots:
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.binary,
                    url,
                    "--clearance",
                    "--wait",
                    str(math.ceil(wait_s)),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError as exc:
                logger.warning("cf-solve %s could not start: %s", self.binary, exc)
                return None
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), wait_s + KILL_GRACE_S)
            except asyncio.TimeoutError:
                logger.info("cf-solve for %s ran past %.0fs and was killed", url, wait_s + KILL_GRACE_S)
                return None
            finally:
                # Also reached when the caller is cancelled: never leave a solver running.
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        summary = next(
            (line for line in stderr.decode(errors="replace").splitlines() if line.startswith("summary HTTP")),
            "",
        )
        if proc.returncode != 0:
            logger.info("cf-solve for %s exited %d: %s", url, proc.returncode, summary or stderr[-300:])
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
            logger.info("cf-solve for %s printed no clearance: %s", url, summary)
            return None
        logger.info("cf-solve for %s: %s", url, summary)
        return Clearance(user_agent, tuple(headers))
