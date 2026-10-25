"""Job queue behind the dashboard's "Run" form (T4.5): validation, command building, one worker.

The queue itself is the ``jobs`` table (``store.enqueue_job`` / ``claim_next_job`` / ``update_job``).
The DB holds only status and fixed category tokens; every byte of child output lives in
``<fork home>/logs/jobs/<id>.log`` (mode 0600).

One worker thread per dashboard process runs one job at a time, as a CLI subprocess with every option
explicit (MISTAKES #20), in its own session so a cancel or timeout kills the whole process group:

* ``analysis`` - ``scan.analysis_argv`` with ``profiles.child_env(trigger="dashboard")``. The worker
  holds the fork run lock for the job's duration (the analysis child does not take it itself).
* ``scan`` / ``daily`` - ``cli.main scan`` / ``cli.main daily --trigger cli``. These commands take the
  run lock themselves, so the worker only *probes* it before starting (and releases it first).

If the lock is held (the daily timer, a CLI run, another dashboard) the job stays ``queued`` and the
worker tries again every ``LOCK_RETRY`` seconds. Cancelling a queued job is one atomic UPDATE;
cancelling a running one sends SIGTERM to the group, SIGKILL after the grace period.

Deviation from the brief: the child is spawned here rather than through ``scan.run_group``, because
``run_group`` blocks without exposing the process, and a running job must be cancellable. The spawn
arguments are identical (new session, stdin closed, cwd = repo root, combined output to the log) and
``scan.kill_group`` does the group kill.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tradingagents.fork import profiles, scan, store
from tradingagents.fork.lock import AlreadyRunning, run_lock
from tradingagents.fork.store.models import Job

logger = logging.getLogger(__name__)

KINDS = ("analysis", "scan", "daily")
KIND_LABELS = {"analysis": "Analysis", "scan": "Trend scan", "daily": "Daily run"}
RUN_KIND = {"analysis": "analysis", "scan": "scan", "daily": "daily"}
TICKER_RE = re.compile(r"^[A-Z0-9^][A-Z0-9.^=-]{0,14}$")   # never a leading "-" (option injection)
ENABLE_ENV = "TRADINGAGENTS_DASHBOARD_JOBS"
POST_RUN_COOLDOWN: float | None = None   # None: daily.LOCK_POLL + 2 (tests and E2E set 0)
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
NY = ZoneInfo("America/New_York")

MAX_QUEUED = 20
ENQUEUE_INTERVAL = 5.0          # seconds between two enqueues (dashboard-wide)
LOCK_RETRY = 30.0               # seconds before a lock-blocked job is tried again
POLL = 1.0                      # idle worker poll
TIMEOUTS = {"analysis": scan.ANALYSIS_TIMEOUT, "scan": 3600, "daily": 4 * 3600}
YOUNG_JOB_AGE = 600.0     # seconds a freshly claimed/spawned row is spared by recovery (no run lock held yet)
TAIL_LINES = 200
TAIL_BYTES = 64 * 1024
LOCK_EXIT_CODE = 3              # what ``scan`` exits with when the run lock is taken

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class JobError(ValueError):
    """A rejected job request; the message is safe to show to the user."""

    def __init__(self, message: str, field: str | None = None, status: int = 400) -> None:
        super().__init__(message)
        self.field = field
        self.status = status


def jobs_enabled() -> bool:
    """Running jobs from the dashboard is opt-in: only ``TRADINGAGENTS_DASHBOARD_JOBS=1`` enables it."""
    return os.environ.get(ENABLE_ENV) == "1"


# --- validation ------------------------------------------------------------------------------

@lru_cache(maxsize=8)
def _session_for(day: date) -> date:
    from tradingagents.fork import daily

    return daily.market_status(datetime(day.year, day.month, day.day, 12, tzinfo=NY)).session_date


def today_ny(now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(NY).date()


def last_session(now: datetime | None = None) -> date:
    """The latest NYSE trade date (today when it is a session)."""
    try:
        return _session_for(today_ny(now))
    except Exception:   # noqa: BLE001 - a calendar problem must not break the form
        return today_ny(now)


def validate(kind: str, ticker: str = "", day: str = "", *, now: datetime | None = None) -> dict[str, str]:
    """Check a request and return the job params. Raises ``JobError`` with a user-facing message."""
    kind = (kind or "").strip()
    if kind not in KINDS:
        raise JobError("Choose what to run: an analysis, a trend scan or a daily run.", "kind")
    if kind != "analysis":
        return {}
    symbol = (ticker or "").strip().upper()
    if not TICKER_RE.fullmatch(symbol):
        raise JobError("Enter a ticker of up to 15 characters: letters, digits and . ^ = - only.", "ticker")
    text = (day or "").strip() or last_session(now).isoformat()
    if not _DATE_RE.match(text):
        raise JobError("Enter the date as YYYY-MM-DD.", "date")
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        raise JobError("That date does not exist. Use YYYY-MM-DD.", "date") from None
    if parsed > today_ny(now):
        raise JobError(f"The date cannot be in the future (today is {today_ny(now).isoformat()} in New York).",
                       "date")
    return {"ticker": symbol, "date": parsed.isoformat()}


def check_capacity(conn: Any, last_enqueue: datetime | None, now: datetime) -> None:
    """Raise a 429 ``JobError`` when the queue is full or the last enqueue was under 5 s ago."""
    if last_enqueue is not None and (now - last_enqueue) < timedelta(seconds=ENQUEUE_INTERVAL):
        raise JobError("One job every 5 seconds. Wait a moment and press Add to queue again.", status=429)
    queued = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'queued'").fetchone()[0]
    if queued >= MAX_QUEUED:
        raise JobError(f"The queue already holds {MAX_QUEUED} jobs. Cancel one or wait for it to drain.",
                       status=429)


def enqueue(conn: Any, kind: str, params: dict[str, str], home: Path) -> int:
    job_id = store.enqueue_job(conn, kind, params)
    store.update_job(conn, job_id, log_path=str(log_path(home, job_id)))
    return job_id


# --- commands and logs -----------------------------------------------------------------------

def build_command(job: Job) -> tuple[list[str], dict[str, str]]:
    """argv and environment of the child for ``job``. Tests and E2E patch this to run a fake child."""
    env = profiles.child_env(trigger="dashboard")
    if job.kind == "analysis":
        symbol, day = str(job.params["ticker"]), str(job.params["date"])
        return scan.analysis_argv(symbol, day, scan.analysts_for(symbol)), env
    base = [sys.executable, "-m", "cli.main"]
    if job.kind == "scan":
        return [*base, "scan", "--top", str(scan_top()), "--analyze-top", "0"], env
    if job.kind == "daily":
        return [*base, "daily", "--profile", "lean", "--analyze-top", "0", "--trigger", "cli"], env
    raise JobError(f"unknown job kind {job.kind!r}")


def scan_top() -> int:
    return 15


def logs_dir(home: Path) -> Path:
    return Path(home) / "logs" / "jobs"


def log_path(home: Path, job_id: int) -> Path:
    return logs_dir(home) / f"{int(job_id)}.log"


def clean_line(line: str) -> str:
    return _CONTROL.sub("", _ANSI.sub("", line.replace("\r", "")))


def read_tail(path: Path, max_lines: int = TAIL_LINES, max_bytes: int = TAIL_BYTES) -> tuple[list[str], bool]:
    """Last ``max_lines`` lines (within the last ``max_bytes``) of a log, ANSI/control codes removed.

    Returns (lines, truncated). A missing, unreadable or symlinked file gives no lines. The text is
    untrusted: callers must only ever render it through autoescape.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return [], False
    try:
        with os.fdopen(fd, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            start = max(0, size - max_bytes)
            handle.seek(start)
            data = handle.read(max_bytes)
    except OSError:
        return [], False
    truncated = start > 0
    lines = data.decode("utf-8", errors="replace").split("\n")
    if truncated and len(lines) > 1:
        lines = lines[1:]   # the first line is cut in the middle (a lone huge line is kept, cut)
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) > max_lines:
        lines, truncated = lines[-max_lines:], True
    return [clean_line(line) for line in lines], truncated


# --- queue operations the routes use -----------------------------------------------------------

def cancel_queued(conn: Any, job_id: int) -> bool:
    """Atomically cancel a job that is still queued; False when it has already been claimed."""
    cur = conn.execute("UPDATE jobs SET status = 'cancelled', finished_at = ? WHERE id = ? AND status = 'queued'",
                       (store.now_iso(), job_id))
    return cur.rowcount == 1


def pid_alive(pid: int | None) -> bool:
    if not pid or pid < 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _is_zombie(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except (OSError, IndexError):
        return False


def _is_our_group_leader(pid: int) -> bool:
    """A live process that looks like a job child of ours: its own session leader running cli.main."""
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        return ("cli.main" in cmdline or "tradingagents" in cmdline) and os.getpgid(pid) == pid
    except (OSError, ProcessLookupError):
        return False


def _kill_orphan_group(pid: int, grace: float) -> None:
    """TERM the group, wait up to ``grace`` for the leader, then KILL the group (not our child: no wait)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGTERM)
    end = time.monotonic() + grace
    while time.monotonic() < end and pid_alive(pid) and not _is_zombie(pid):
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def recover_orphans(conn: Any, grace: float = scan.KILL_GRACE, home: str | os.PathLike | None = None) -> list[int]:
    """Fail every ``running`` job left by a previous dashboard (failed/orphaned).

    A child of that dashboard may still be running (it has its own session, so it survives): when the
    pid is alive and verifiably ours (cmdline mentions cli.main/tradingagents, and it leads its own
    group) its group is stopped first (TERM, grace, KILL). Any other live pid is left alone.

    Every live job holds the run lock (worker or child), so recovery first takes it non-blocking: if it
    is held, someone (e.g. another dashboard) is running and nothing is touched (T4.13).
    """
    try:
        with run_lock(home):
            return _recover_locked(conn, grace)
    except AlreadyRunning:
        logger.warning("orphan_recovery_skipped_lock_held")
        return []


def _is_young(job: Job) -> bool:
    """True while the row is younger than YOUNG_JOB_AGE (unparseable stamps count as old)."""
    stamp = job.started_at or job.created_at
    try:
        started = datetime.fromisoformat(stamp).replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return False
    return (datetime.now(UTC) - started).total_seconds() <= YOUNG_JOB_AGE


def _recover_locked(conn: Any, grace: float) -> list[int]:
    fixed = []
    for job in store.list_jobs(conn, status="running", limit=1000):
        pid = job.pid
        # Mid-handoff: a NULL pid is claimed-not-spawned (T4.14); a scan/daily child has a pid but takes the
        # run lock only after its imports (spawn->lock gap, T4.16). Analysis holds the lock from claim.
        if _is_young(job) and (not pid or job.kind in ("scan", "daily")):
            continue
        if pid and pid != os.getpid() and pid_alive(pid) and _is_our_group_leader(pid):
            _kill_orphan_group(pid, grace * 3 if job.kind in ("scan", "daily") else grace)
        store.update_job(conn, job.id, status="failed", error_category="orphaned", pid=None)
        fixed.append(job.id)
    return fixed


def link_run(conn: Any, job: Job) -> int | None:
    """Best effort: the run row the child created while the job ran (the job's own kind, newest)."""
    if not job.started_at:
        return None
    row = conn.execute("SELECT id FROM runs WHERE kind = ? AND started_at >= ? ORDER BY id DESC LIMIT 1",
                       (RUN_KIND[job.kind], job.started_at)).fetchone()
    return row["id"] if row else None


# --- worker ------------------------------------------------------------------------------------

def spawn(argv: list[str], env: dict[str, str], log_fd: int) -> subprocess.Popen:
    """Same arguments as ``scan.run_group``: own session, stdin closed, cwd = repo root."""
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log_fd, stderr=subprocess.STDOUT, env=env,
                            cwd=scan.REPO_ROOT, start_new_session=True)


class Worker:
    """Runs queued jobs one at a time. ``tick`` is synchronous (tests); ``start`` loops it in a thread."""

    def __init__(self, db_path: str | os.PathLike | None, home: str | os.PathLike, *,
                 lock_retry: float = LOCK_RETRY, grace: float | None = None, poll: float = POLL,
                 timeouts: dict[str, float] | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 post_run_cooldown: float | None = None) -> None:
        from tradingagents.fork import daily

        self.db_path = db_path
        self.home = Path(home)
        self.lock_retry = lock_retry
        self.grace = scan.KILL_GRACE if grace is None else grace
        self.poll = poll
        # After a job, stay off the run lock long enough for a timer run polling it to win (T4.10).
        if post_run_cooldown is None:
            post_run_cooldown = POST_RUN_COOLDOWN if POST_RUN_COOLDOWN is not None else daily.LOCK_POLL + 2
        self.post_run_cooldown = post_run_cooldown
        self._cooldown_until = 0.0
        self.timeouts = {**TIMEOUTS, **(timeouts or {})}
        self.monotonic = monotonic
        self._next_try = 0.0
        self._cancel: set[int] = set()
        self._current: int | None = None
        self._state = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        conn = store.connect(self.db_path)
        try:
            recover_orphans(conn, grace=self.grace, home=self.home)
        finally:
            conn.close()
        self._thread = threading.Thread(target=self._loop, name="job-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def grace_for(self, kind: str) -> float:
        """SIGTERM-to-SIGKILL grace. scan and daily children run their own ``run_group`` cleanup of
        grandchildren (``scan.KILL_GRACE`` each), so they get three times as long."""
        return self.grace * 3 if kind in ("scan", "daily") else self.grace

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wake(self) -> None:
        """A job was just enqueued: try now, even if a lock retry was pending."""
        self._next_try = 0.0
        self._wake.set()

    def request_cancel(self, job_id: int) -> bool:
        """Ask for a running job to be killed. False when this worker is not running that job."""
        with self._state:
            if self._current != job_id:
                return False
            self._cancel.add(job_id)
            return True

    # -- loop
    def _loop(self) -> None:
        conn = None
        while not self._stop.is_set():
            try:
                if conn is None:
                    conn = store.connect(self.db_path)
                outcome = self.tick(conn)
            except Exception:   # noqa: BLE001 - the worker must outlive any single failure
                outcome = "error"
                if conn is not None:
                    with contextlib.suppress(Exception):
                        conn.close()
                    conn = None
            if outcome != "ran":
                self._wake.wait(self.poll if outcome != "error" else max(self.poll, 2.0))
                self._wake.clear()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def tick(self, conn: Any | None = None) -> str:
        """One scheduling step: ``idle`` | ``waiting`` | ``lock_held`` | ``ran``."""
        own = conn is None
        conn = conn or store.connect(self.db_path)
        try:
            return self._tick(conn)
        finally:
            if own:
                conn.close()

    def _tick(self, conn: Any) -> str:
        now = self.monotonic()
        if now < self._next_try or now < self._cooldown_until:
            return "waiting"
        head = conn.execute("SELECT id FROM jobs WHERE status = 'queued' ORDER BY id LIMIT 1").fetchone()
        if head is None:
            return "idle"
        with ExitStack() as stack:
            try:
                stack.enter_context(run_lock(self.home))
            except AlreadyRunning:
                self._next_try = self.monotonic() + self.lock_retry
                return "lock_held"
            job = store.claim_next_job(conn, pid=None)   # pid is set after spawn (child's own pid), T4.14
            if job is None:   # cancelled between the peek and the claim
                return "idle"
            if job.kind != "analysis":
                stack.close()   # scan and daily take the lock themselves
            try:
                self._run(conn, job)
            finally:
                # wake() cannot clear this: the timer's lock poll must get a window between jobs
                self._cooldown_until = self.monotonic() + self.post_run_cooldown
        return "ran"

    def _finish(self, conn: Any, job: Job, status: str, category: str | None = None) -> None:
        run_id = None
        with contextlib.suppress(Exception):
            run_id = link_run(conn, store.get_job(conn, job.id) or job)
        if run_id is not None:
            store.update_job(conn, job.id, run_id=run_id)
        store.update_job(conn, job.id, status=status, error_category=category, pid=None)

    def _run(self, conn: Any, job: Job) -> None:
        with self._state:
            self._current = job.id
        proc: subprocess.Popen | None = None
        try:
            path = log_path(self.home, job.id)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            os.fchmod(fd, 0o600)
            store.update_job(conn, job.id, log_path=str(path))
            try:
                argv, env = build_command(job)
                proc = spawn(argv, env, fd)
            except (OSError, KeyError, JobError):
                self._finish(conn, job, "failed", "spawn_failed")
                return
            finally:
                os.close(fd)
            store.update_job(conn, job.id, pid=proc.pid)
            status, category = self._supervise(job, proc)
            self._finish(conn, job, status, category)
        except Exception:   # noqa: BLE001 - never leave a job stuck in "running"
            if proc is not None:
                scan.kill_group(proc, 0.0)
            with contextlib.suppress(Exception):
                self._finish(conn, job, "failed", "worker_error")
        finally:
            with self._state:
                self._current = None
                self._cancel.discard(job.id)

    def _supervise(self, job: Job, proc: subprocess.Popen) -> tuple[str, str | None]:
        deadline = self.monotonic() + self.timeouts.get(job.kind, TIMEOUTS["analysis"])
        while True:
            try:
                rc = proc.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                pass
            with self._state:
                cancelled = job.id in self._cancel
            if cancelled:
                scan.kill_group(proc, self.grace_for(job.kind))
                return "cancelled", None
            if self._stop.is_set():
                scan.kill_group(proc, self.grace_for(job.kind))
                return "failed", "shutdown"
            if self.monotonic() > deadline:
                scan.kill_group(proc, self.grace_for(job.kind))
                return "failed", "timeout"
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)   # stragglers the finished leader left behind
        with self._state:
            if job.id in self._cancel:   # cancelled just as it finished: honour the request
                return "cancelled", None
        if rc == 0:
            return "done", None
        return "failed", "lock_held" if rc == LOCK_EXIT_CODE else "exit_nonzero"
