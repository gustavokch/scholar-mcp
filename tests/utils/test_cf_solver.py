"""CloudflareSolver drives an operator-built ``cf-solve``; here a fake script plays it."""

import asyncio
import json
import logging
import os
import stat
import sys
import textwrap
import time

import httpx
import pytest

from scholar_mcp.utils import cf_solver
from scholar_mcp.utils.cf_solver import (
    Clearance,
    CloudflareSolver,
    is_cloudflare_challenge,
)
from scholar_mcp.utils.http import redact_url

URL = "https://www.nejm.org/doi/pdf/10.1056/NEJMoa2034577"
CHALLENGE = "<html><head><title>Just a moment...</title></head></html>"


def _solver(tmp_path, body: str, max_concurrent: int = 2) -> CloudflareSolver:
    path = tmp_path / "cf-solve"
    path.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n" + textwrap.dedent(body))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return CloudflareSolver(str(path), max_concurrent=max_concurrent)


async def test_clearance_parses_header_lines(tmp_path):
    argv_file = tmp_path / "argv.json"
    solver = _solver(
        tmp_path,
        f"""
        json.dump(sys.argv[1:], open({str(argv_file)!r}, "w"))
        print("user-agent: UA-1")
        print("cookie: cf_clearance=abc")
        print("accept: */*")
        print("summary HTTP 200 after 2300 ms", file=sys.stderr)
        """,
    )

    clearance = await solver.clearance(URL, wait_s=7.5, log_url=URL)

    assert clearance == Clearance("UA-1", (("cookie", "cf_clearance=abc"), ("accept", "*/*")))
    assert json.loads(argv_file.read_text()) == [URL, "--clearance", "--wait", "8"]


@pytest.mark.parametrize(
    "body",
    [
        'print("user-agent: UA-1"); print("cookie: cf_clearance=abc"); sys.exit(1)',
        "pass",
    ],
    ids=["non-zero-exit", "empty-output"],
)
async def test_clearance_none_on_failed_solve(tmp_path, body):
    assert await _solver(tmp_path, body).clearance(URL, wait_s=5, log_url=URL) is None


async def test_clearance_none_when_binary_missing(tmp_path):
    solver = CloudflareSolver(str(tmp_path / "absent"))

    assert await solver.clearance(URL, wait_s=5, log_url=URL) is None


async def test_clearance_kills_hung_solver(tmp_path, monkeypatch):
    monkeypatch.setattr(cf_solver, "KILL_GRACE_S", 0.5)
    monkeypatch.setattr(cf_solver, "SOLVE_MIN_BUDGET_S", 0.2)
    pid_file = tmp_path / "pid"
    solver = _solver(
        tmp_path,
        f"""
        open({str(pid_file)!r}, "w").write(str(os.getpid()))
        time.sleep(60)
        """,
    )

    started = time.monotonic()
    assert await solver.clearance(URL, wait_s=0.5, log_url=URL) is None

    assert time.monotonic() - started < 5
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


async def test_cancelled_caller_kills_solver(tmp_path):
    pid_file = tmp_path / "pid"
    solver = _solver(
        tmp_path,
        f"""
        open({str(pid_file)!r}, "w").write(str(os.getpid()))
        time.sleep(60)
        """,
    )
    task = asyncio.create_task(solver.clearance(URL, wait_s=30, log_url=URL))
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.05)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


async def test_clearance_refuses_non_http_url(tmp_path):
    ran = tmp_path / "ran"
    solver = _solver(tmp_path, f"open({str(ran)!r}, 'w').close()")

    assert await solver.clearance("file:///etc/passwd", wait_s=5, log_url="file:///etc/passwd") is None
    assert not ran.exists()


async def test_clearance_stopped_at_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(cf_solver, "SOLVE_MIN_BUDGET_S", 0.2)
    pid_file = tmp_path / "pid"
    solver = _solver(
        tmp_path,
        f"""
        open({str(pid_file)!r}, "w").write(str(os.getpid()))
        time.sleep(60)
        """,
    )

    started = time.monotonic()
    assert await solver.clearance(URL, wait_s=20, log_url=URL, deadline=started + 1) is None

    assert time.monotonic() - started < 2
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


async def test_queued_clearance_gives_up_at_deadline_without_launching(tmp_path, monkeypatch):
    monkeypatch.setattr(cf_solver, "SOLVE_MIN_BUDGET_S", 0.2)
    launches = tmp_path / "launches"
    solver = _solver(
        tmp_path,
        f"""
        open({str(launches)!r}, "a").write("x")
        time.sleep(60)
        """,
        max_concurrent=1,
    )
    holder = asyncio.create_task(solver.clearance(URL, wait_s=30, log_url=URL))
    for _ in range(100):
        if launches.exists():
            break
        await asyncio.sleep(0.05)

    started = time.monotonic()
    assert await solver.clearance(URL, wait_s=20, log_url=URL, deadline=started + 0.5) is None

    assert time.monotonic() - started < 1.5
    assert launches.read_text() == "x"
    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await holder


async def test_clearance_not_launched_without_min_budget(tmp_path):
    ran = tmp_path / "ran"
    solver = _solver(tmp_path, f"open({str(ran)!r}, 'w').close()")

    deadline = time.monotonic() + cf_solver.SOLVE_MIN_BUDGET_S - 1
    assert await solver.clearance(URL, wait_s=20, log_url=URL, deadline=deadline) is None

    assert not ran.exists()


async def test_admit_is_asked_once_a_slot_frees_and_can_refuse_the_launch(tmp_path):
    launches = tmp_path / "launches"
    solver = _solver(
        tmp_path,
        f"""
        open({str(launches)!r}, "a").write("x")
        time.sleep(0.6)
        """,
        max_concurrent=1,
    )
    holder = asyncio.create_task(solver.clearance(URL, wait_s=30, log_url=URL))
    for _ in range(100):
        if launches.exists():
            break
        await asyncio.sleep(0.05)
    asked = []

    async def refuse(latest):
        asked.append((time.monotonic(), latest))
        return False

    started = time.monotonic()
    deadline = started + 10
    assert await solver.clearance(URL, wait_s=20, log_url=URL, deadline=deadline, admit=refuse) is None
    await holder

    ((asked_at, latest),) = asked
    assert asked_at - started >= 0.4
    assert latest <= deadline - cf_solver.SOLVE_MIN_BUDGET_S
    assert launches.read_text() == "x"


async def test_logs_never_show_the_token(tmp_path, caplog):
    secret_url = "https://pdf.example/a.pdf?token=s3cret&pad=" + "x" * 100
    # The solver's diagnostics quote a cut-off prefix of the URL.
    solver = _solver(
        tmp_path, 'print("navigating to " + sys.argv[1][:80], file=sys.stderr); sys.exit(1)'
    )
    caplog.set_level(logging.INFO, logger="scholar_mcp.utils.cf_solver")

    assert await solver.clearance(secret_url, wait_s=5, log_url=redact_url(secret_url)) is None

    assert "s3cret" not in caplog.text
    assert "token=REDACTED" in caplog.text


def test_is_cloudflare_challenge():
    assert is_cloudflare_challenge(httpx.Response(403, headers={"cf-mitigated": "challenge"}))
    assert is_cloudflare_challenge(httpx.Response(403, html=CHALLENGE))
    assert is_cloudflare_challenge(httpx.Response(503, html=CHALLENGE))
    assert not is_cloudflare_challenge(httpx.Response(403, html="<p>Forbidden</p>"))
    assert not is_cloudflare_challenge(httpx.Response(200, html=CHALLENGE))
