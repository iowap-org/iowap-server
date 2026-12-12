"""T-276: security hardening from the 2026-12-12 external review.

Part 1 (review F-01, P1): CSRF token comparison must be constant-time.
``api/v2/dashboard.py::_verify_csrf`` used plain ``!=`` on the two tokens
(a timing oracle on the first differing byte); it now compares via
``secrets.compare_digest`` while keeping the same fail-closed contract:
missing, empty, or mismatched pairs still answer 403 with no crash.

Part 2 (review F-07, P3): the session secret gate must fail closed AT
STARTUP and before any side effect. ``main.lifespan`` rejects a missing or
short (<32 chars) ``RELAY_SESSION_SECRET`` BEFORE the T-271 lock guard and
before ``init_db()`` — a secret-less start must not write the relay DB
(``session_secret`` is not a settings_override key, so nothing later can
supply it). Verified with real server subprocesses (the production
``relay-server`` console script on a hermetic HOME), mirroring the
T-271 singleton-guard test harness.
"""

import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest
from fastapi import HTTPException
from relay_server.api.v2.dashboard import _verify_csrf
from relay_server.config import settings
from relay_server.core.db import init_db
from relay_server.core.session import sign_user_cookie
from relay_server.main import app
from starlette.requests import Request

# Same deterministic literal as tests/conftest.py (copied by convention,
# see test_t245_slot_types.py provenance comments).
_TEST_SESSION_SECRET = "0123456789abcdef" * 4
_SHORT_SECRET = "too-short-but-present"  # 22 chars < 32

_REPO_ROOT = Path(__file__).resolve().parent.parent
_VENV_PY = _REPO_ROOT / ".venv" / "bin" / "python"
VENV_PY = str(_VENV_PY if _VENV_PY.exists() else Path(sys.executable))

# Start via the real console script (the production/systemd entry point).
# ``python -m relay_server.main`` is NOT usable here: runpy loads the module
# as ``__main__`` while uvicorn re-imports ``relay_server.main`` as a second
# module instance with a fresh ``_server_lock_fd`` — the T-271 guard then
# flocks the same lock file through a second fd in the same process and
# self-conflicts (exit 3) before any assertion is meaningful.
_RELAY_SERVER = _REPO_ROOT / ".venv" / "bin" / "relay-server"


def _server_argv(port: int) -> list[str]:
    if _RELAY_SERVER.exists():
        return [str(_RELAY_SERVER), "server", "--port", str(port)]
    # Non-editable/CI fallback: import the module ONCE as its real name, so
    # uvicorn's string-based app import reuses the same module globals and
    # the singleton latch behaves like the console script.
    return [
        VENV_PY,
        "-c",
        (
            "import sys; sys.argv = ['relay-server', 'server', '--port', "
            f"'{port}']; from relay_server.main import main; main()"
        ),
    ]

BASE = "/relay/v2/dashboard"


# ── Part 1: F-01 — _verify_csrf contract (constant-time compare) ──────────


def _csrf_request(cookie_token, header_token):
    """Minimal starlette Request carrying only the two CSRF inputs.

    ``None`` omits the transport entirely; ``""`` sends the empty token
    (valid HTTP, empty value) — both must end as a 403, neither may crash
    the comparison (review F-01 follow-up requirement).
    """
    headers = []
    if cookie_token is not None:
        headers.append((b"cookie", b"relay_csrf=" + cookie_token.encode()))
    if header_token is not None:
        headers.append((b"x-csrf-token", header_token.encode()))
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "query_string": b"",
        "headers": headers,
    }
    return Request(scope)


def test_csrf_matching_tokens_pass():
    assert _verify_csrf(_csrf_request("same-token", "same-token")) is None


def test_csrf_mismatch_returns_403():
    with pytest.raises(HTTPException) as excinfo:
        _verify_csrf(_csrf_request("first-token", "second-token"))
    assert excinfo.value.status_code == 403


def test_csrf_both_missing_returns_403_without_crash():
    """Both inputs absent — the guard rejects before any comparison."""
    with pytest.raises(HTTPException) as excinfo:
        _verify_csrf(_csrf_request(None, None))
    assert excinfo.value.status_code == 403


def test_csrf_both_empty_strings_return_403_without_crash():
    """Both inputs present but empty — reject, never crash the endpoint."""
    with pytest.raises(HTTPException) as excinfo:
        _verify_csrf(_csrf_request("", ""))
    assert excinfo.value.status_code == 403


def test_csrf_half_present_returns_403():
    with pytest.raises(HTTPException):
        _verify_csrf(_csrf_request("token", None))
    with pytest.raises(HTTPException):
        _verify_csrf(_csrf_request(None, "token"))


def test_csrf_non_ascii_mismatch_returns_403_without_crash():
    """Header-side tokens are attacker writable and starlette decodes them
    as latin-1, so any non-ASCII byte can reach the comparison. Str-mode
    ``secrets.compare_digest`` raises TypeError ("non-ASCII characters is
    not supported") — that would turn an ordinary mismatch 403 into a 500.
    The comparison rides on .encode() bytes precisely so every mismatch
    stays a clean 403, no crash (same contract as the legacy ``!=``).
    """
    for weird in ("ü mismatch", "token-ü", "\xff\xfe"):
        with pytest.raises(HTTPException) as excinfo:
            _verify_csrf(_csrf_request("ascii-cookie", weird))
        assert excinfo.value.status_code == 403


def test_csrf_uses_constant_time_compare():
    """F-01 regression pin: the comparison rides on secrets.compare_digest.

    A naive ``==``/``!=`` chain is byte-ordered and timing-observable; the
    fix must delegate to the stdlib constant-time helper. Checked via
    source inspection (a value-level timing assertion is not portable).
    """
    import inspect

    from relay_server.api.v2 import dashboard

    source = inspect.getsource(dashboard._verify_csrf)
    assert "secrets.compare_digest(" in source
    assert "cookie_token != header_token" not in source
    assert "cookie_token == header_token" not in source


# ── Part 1: F-01 wiring — real route rejects a mismatched header with 403 ──


@pytest.fixture(autouse=True)
def fresh_db():
    """T-193-style temporary DB per test (see test_dashboard_auth_details)."""
    with tempfile.TemporaryDirectory() as tmp:
        settings.db_path = Path(tmp) / "t276.db"
        settings.session_cookie_secure = False
        init_db()
        yield


def _planted_session(cookie_token, header_token=None):
    """TestClient with a planted master session + CSRF pair to compare."""
    from fastapi.testclient import TestClient

    client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
    client.cookies.set(
        "relay_user",
        sign_user_cookie({"user_id": "__master__", "username": "master"}),
        domain="testserver.local",
    )
    client.cookies.set("relay_csrf", cookie_token, domain="testserver.local")
    headers = {"X-CSRF-Token": header_token} if header_token is not None else {}
    return client, headers


def test_logout_with_mismatched_csrf_header_rejected_at_http_level():
    """End-to-end: valid session + CSRF cookie/header mismatch → 403."""
    client, headers = _planted_session("cookie-side-token", "header-side-token")
    r = client.post(f"{BASE}/logout", headers=headers)
    assert r.status_code == 403
    assert "CSRF token mismatch" in r.text


def test_logout_with_matching_csrf_tokens_accepted():
    """Control: identical cookie/header pair passes the CSRF gate."""
    client, headers = _planted_session("shared-token", "shared-token")
    r = client.post(f"{BASE}/logout", headers=headers)
    assert r.status_code != 403


# ── Part 2: F-07 — fail-closed at server start, before any DB write ───────


def _hermetic_env(tmp, secret):
    """Env base for a real server start (T-271 harness pattern).

    ``RELAY_SESSION_SECRET`` is deliberately NOT inherited: the conftest
    injects a valid one into the running process, but each subprocess
    decides its own secret state (``None`` = key absent entirely).
    """
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.pop("RELAY_SESSION_SECRET", None)
    env.update(
        {
            "HOME": str(tmp),
            "RELAY_DB_PATH": str(tmp / "server.db"),
            "RELAY_CONFIG_PATH": str(tmp / "config.yaml"),  # nonexistent → no YAML
            "RELAY_HOST": "127.0.0.1",
        }
    )
    if secret is not None:
        env["RELAY_SESSION_SECRET"] = secret
    return env


def _start_server_for_exit(env, port, timeout=30):
    """Run the console-script server start and collect (rc, stdout, stderr).

    For startup failure paths the process is expected to EXIT by itself.
    """
    return subprocess.run(
        _server_argv(port),
        env=env,
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
        # Nonzero exit is the assertion for the failure paths — never check.
        check=False,
    )


def test_server_start_without_secret_fails_loud_before_db_write():
    """F-07: no RELAY_SESSION_SECRET → startup dies loudly, DB untouched."""
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        db = tmp / "server.db"
        # Empty file = a valid, pristine (zero-schema) SQLite database:
        # it lets init_db() succeed on the OLD check-order (which then
        # wrote the schema before failing), so the "before any DB write"
        # assertion is exactly what turns the pre-fix behavior red.
        db.write_bytes(b"")
        proc = _start_server_for_exit(_hermetic_env(tmp, None), port=18793)
        assert proc.returncode != 0, (proc.stdout[-1000:], proc.stderr[-1000:])
        assert "RELAY_SESSION_SECRET" in proc.stderr, proc.stderr[-1200:]
        assert "32" in proc.stderr, proc.stderr[-1200:]
        # fail-closed BEFORE any side effect: init_db was never reached,
        # the file is still the pristine zero-byte database
        assert db.stat().st_size == 0
        # the failure is the secret gate, not the T-271 lock guard
        assert "another iowap-server holds" not in proc.stderr


def test_server_start_with_short_secret_fails_loud_before_db_write():
    """F-07: secret present but < 32 chars → same loud, early failure."""
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        db = tmp / "server.db"
        db.write_bytes(b"")  # pristine zero-byte SQLite database (see above)
        env = _hermetic_env(tmp, _SHORT_SECRET)
        proc = _start_server_for_exit(env, port=18794)
        assert proc.returncode != 0, (proc.stdout[-1000:], proc.stderr[-1000:])
        assert "RELAY_SESSION_SECRET" in proc.stderr, proc.stderr[-1200:]
        assert "32" in proc.stderr, proc.stderr[-1200:]
        assert db.stat().st_size == 0


def test_server_start_with_valid_secret_serves_health_and_initializes_db():
    """Control: the reordered gate lets a valid start fully come up."""
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        db = tmp / "server.db"
        db.write_bytes(b"")  # pristine zero-byte SQLite database
        env = _hermetic_env(tmp, _TEST_SESSION_SECRET)
        proc = subprocess.Popen(
            _server_argv(18795),
            env=env,
            cwd=str(_REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 30
            healthy = False
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(
                        "http://127.0.0.1:18795/health", timeout=2
                    ) as resp:
                        if resp.status == 200:
                            healthy = True
                            break
                except OSError:
                    pass
                time.sleep(0.25)
            assert healthy, (proc.poll(), "health never came up")
            # the healthy start DID initialize the DB (gate sits before it)
            assert db.stat().st_size > 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
