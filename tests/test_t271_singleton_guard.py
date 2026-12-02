"""T-271: server singleton guard — flock on <relay home>/server.lock.

Befund (externe Review, in der Sandbox repliziert): ``init_db()`` läuft im
Server-Startpfad, ``uvicorn.bind`` passiert erst danach — ein zweiter Start
auf belegtem Port schrieb die DB an, bevor der Bind-Fehler kam: Orphan-DB /
Split-Brain.

Fix: non-blocking exclusive ``flock`` (stdlib, POSIX) auf
``settings.db_path.parent / "server.lock"`` — das Relay-Home wandert mit der
DB-Konfiguration, nichts wird hardcodiert. Keine Lock-Path-Annahmen:
``db_path.parent`` IST das konfigurierte Home (``RELAY_DB_PATH``/config.yaml).

Verträge (Plan-Brief):
* Lock gehalten → ``ERROR: another iowap-server holds <lock path> …`` auf
  stderr und Exit BEFORE ``init_db`` — kein DB-Write in der Kollision.
* Lock-Halten als Modul-Global, Prozess-LifeCycle; bereits im selben Prozess
  gehalten → kein Re-Acquire (wichtig für Tests/CI: Code, der ``app``
  importiert (z. B. check_api_routes.py unter hermetischem HOME), funktioniert
  unverändert UND ein In-Prozess-Re-Entry ist kein Fehler).
* Negativ-Test: subprocess-Start während Lock gehalten → Exit-Code != 0, DB
  unverändert.

Invokation: Subprocess läuft mit dem Repo-Venv-Interpreter
(``env -u PYTHONPATH``, Repo-Konvention) — niemals dem Tooling-Venv.
"""

import fcntl
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_VENV_PY = _REPO_ROOT / ".venv" / "bin" / "python"
VENV_PY = str(_VENV_PY if _VENV_PY.exists() else Path(sys.executable))


def _start_env(tmp: Path) -> dict:
    """Hermetic env: paths inside tmp, no PYTHONPATH (repo convention)."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(
        {
            "HOME": str(tmp),
            "RELAY_DB_PATH": str(tmp / "server.db"),
            "RELAY_CONFIG_PATH": str(tmp / "config.yaml"),  # nonexistent → no YAML overrides
            "RELAY_SESSION_SECRET": "0123456789abcdef" * 4,  # tests/conftest.py literal
        }
    )
    return env


def _hold_lock(tmp: Path) -> int:
    """Hold the exact lock the server guard derives (db_path.parent/server.lock)."""
    fd = os.open(tmp / "server.lock", os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_second_start_while_lock_held_exits_nonzero_and_leaves_db_untouched():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        db = tmp / "server.db"
        db.write_bytes(b"T271-SENTINEL\n")
        lock_fd = _hold_lock(tmp)
        try:
            proc = subprocess.run(
                [VENV_PY, "-m", "relay_server.main", "server", "--port", "18787"],
                env=_start_env(tmp),
                cwd=str(_REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            os.close(lock_fd)
        assert proc.returncode != 0, (
            proc.returncode,
            proc.stdout[-1000:],
            proc.stderr[-1000:],
        )
        assert "another iowap-server holds" in proc.stderr, proc.stderr[-1000:]
        # kein DB-Write in der Kollision — die Datei bleibt Byte fuer Byte
        assert db.read_bytes() == b"T271-SENTINEL\n"


def test_import_without_start_does_not_conflict_with_held_lock():
    """The import contract (check_api_routes.py under hermetic HOME) survives."""
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        lock_fd = _hold_lock(tmp)
        try:
            proc = subprocess.run(
                [VENV_PY, "-c", "import relay_server.main; print('import-ok')"],
                env=_start_env(tmp),
                cwd=str(_REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            os.close(lock_fd)
        assert proc.returncode == 0, proc.stderr[-1000:]
        assert "import-ok" in proc.stdout


def test_same_process_reacquire_is_noop():
    """Re-entry in the SAME process acquires nothing new (tests/CI lifetime)."""
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        from relay_server.config import settings
        import relay_server.main as main_mod

        original_db_path = settings.db_path
        original_fd = main_mod._server_lock_fd
        try:
            settings.db_path = tmp / "noop.db"
            # Deterministic in any process state: clear the latch (in a full
            # suite run an earlier test may already hold a lock on ITS tmp).
            main_mod._server_lock_fd = None
            main_mod._acquire_server_lock()
            first_fd = main_mod._server_lock_fd
            main_mod._acquire_server_lock()  # must be a silent no-op
            assert main_mod._server_lock_fd is first_fd
        finally:
            settings.db_path = original_db_path
            main_mod._server_lock_fd = original_fd
        assert first_fd is not None
        assert (tmp / "server.lock").exists()
