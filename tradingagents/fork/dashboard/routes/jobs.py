"""T4.5: the Jobs page, the guarded enqueue/cancel actions and the live log tail.

Worker start (documented choice): ``create_app`` cannot be edited and FastAPI ignores a sub-router's
lifespan, so the single ``jobs.Worker`` is started on the first request to any Jobs route (router
dependency ``ensure_worker``) and kept on ``app.state.job_worker``. It is a daemon thread, so it dies
with the dashboard; queued jobs survive in the DB and run as soon as someone opens Jobs after a restart,
and orphaned ``running`` jobs are marked failed when the worker starts. ``AUTOSTART = False`` (tests)
leaves the worker off.

Writes (POST /jobs, POST /jobs/{id}/cancel) apply the same Origin / Sec-Fetch-Site rule as
``/health/refresh`` and validate every field server-side. Log text is untrusted: it only reaches HTML
through autoescape, and the tail reads at most the last 200 lines / 64 KB.
"""

from __future__ import annotations

import threading
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from tradingagents.fork import jobs as jobs_mod, scan, store
from tradingagents.fork.dashboard.app import NAV, Conn, clip, render
from tradingagents.fork.dashboard.routes.health import origin_allowed

AUTOSTART = True
LIST_LIMIT = 50
_SQLITE_MAX_ID = 2**63 - 1
_start_lock = threading.Lock()
TONES = {"queued": "mute", "running": "info", "done": "pos", "failed": "neg", "cancelled": "mute"}
CATEGORY_TEXT = {"orphaned": "dashboard stopped mid-run", "timeout": "timed out", "lock_held": "run lock was taken",
                 "exit_nonzero": "exited with an error", "spawn_failed": "could not start",
                 "worker_error": "worker error", "shutdown": "dashboard shut down"}


def ensure_worker(request: Request) -> None:
    app = request.app
    if not AUTOSTART or not jobs_mod.jobs_enabled() or getattr(app.state, "job_worker", None) is not None:
        return
    with _start_lock:
        if getattr(app.state, "job_worker", None) is None:
            worker = jobs_mod.Worker(app.state.db_path, app.state.fork_home)
            worker.start()
            app.state.job_worker = worker


router = APIRouter(dependencies=[Depends(ensure_worker)])


# --- view models --------------------------------------------------------------------------------

def _params_text(job: Any) -> str:
    p = job.params if isinstance(job.params, dict) else {}
    if job.kind == "analysis" and p.get("ticker"):
        return f"{clip(str(p.get('ticker')), 20)} on {clip(str(p.get('date', '')), 12)}"
    return "no options"


def job_view(job: Any) -> dict[str, Any]:
    return {
        "id": job.id, "kind": job.kind, "label": jobs_mod.KIND_LABELS.get(job.kind, job.kind),
        "status": job.status, "tone": TONES.get(job.status, "mute"), "params": _params_text(job),
        "created": job.created_at, "started": job.started_at, "finished": job.finished_at,
        "run_id": job.run_id, "error": CATEGORY_TEXT.get(job.error_category or "", (job.error_category or "").replace("_", " ")) or None,
        "active": job.status in ("queued", "running"),
        "cancellable": jobs_mod.jobs_enabled() and job.status in ("queued", "running"),
    }


def tail_view(request: Request, job: Any | None) -> dict[str, Any]:
    """Log card data for ``job`` (None: nothing to show)."""
    if job is None:
        return {"job": None, "lines": [], "truncated": False, "poll": False}
    lines, truncated = jobs_mod.read_tail(jobs_mod.log_path(request.app.state.fork_home, job.id))
    view = job_view(job)
    return {"job": view, "lines": lines, "truncated": truncated, "poll": view["active"],
            "waiting": job.status == "queued"}


def panel_context(request: Request, conn: Any) -> dict[str, Any]:
    jobs = store.list_jobs(conn, limit=LIST_LIMIT)
    running = next((j for j in jobs if j.status == "running"), None)
    followed = running or next((j for j in jobs if j.status in ("done", "failed", "cancelled")), None)
    queued = sum(1 for j in jobs if j.status == "queued")
    worker = getattr(request.app.state, "job_worker", None)
    return {"rows": [job_view(j) for j in jobs], "tail": tail_view(request, followed),
            "active": running is not None or queued > 0, "n_queued": queued, "worker_off": worker is None,
            "lock_note": "Waiting for the run lock" if (running is None and queued) else None}


def form_defaults(request: Request, values: dict[str, str] | None = None) -> dict[str, str]:
    now = request.app.state.now()
    base = {"kind": "analysis", "ticker": "", "date": jobs_mod.last_session(now).isoformat()}
    base.update(values or {})
    return base


def page(request: Request, conn: Conn, *, status_code: int = 200, notice: tuple[str, str] | None = None,
         values: dict[str, str] | None = None, field: str | None = None) -> HTMLResponse:
    now = request.app.state.now()
    return render(request, "jobs.html", status_code=status_code, active="jobs", page_title="Jobs",
                  j=panel_context(request, conn), form=form_defaults(request, values), notice=notice,
                  error_field=field, today=jobs_mod.today_ny(now).isoformat(), kinds=jobs_mod.KINDS,
                  jobs_enabled=jobs_mod.jobs_enabled(), repo_path=str(scan.REPO_ROOT),
                  enable_env=jobs_mod.ENABLE_ENV,
                  kind_labels=jobs_mod.KIND_LABELS, ticker_pattern=jobs_mod.TICKER_RE.pattern)


def _fragment(request: Request, template: str, block: str, **context: Any) -> HTMLResponse:
    env = request.app.state.templates.get_template(template)
    ctx = {"request": request, "nav": NAV, "now": request.app.state.now(), "active": "jobs",
           "page_title": "Jobs", **context}
    html = "".join(env.blocks[block](env.new_context(ctx)))
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


def _error(request: Request, status: int, title: str, detail: str) -> HTMLResponse:
    return render(request, "error.html", status_code=status, code=status, title=title, detail=detail)


def _job_id(raw: str) -> int | None:
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 18 and int(raw) <= _SQLITE_MAX_ID else None


def _refused() -> Response:
    return Response("Cross-origin request refused.", status_code=403, media_type="text/plain")


def _disabled(request: Request) -> HTMLResponse:
    return _error(request, 503, "Jobs are disabled",
                  f"Jobs are disabled; set {jobs_mod.ENABLE_ENV}=1 (runs from {scan.REPO_ROOT}; "
                  "use the release clone for production).")


def _guard(request: Request) -> Response | None:
    """The /health/refresh origin rule (the dashboard sends ``Referrer-Policy: same-origin``, so a
    same-origin form post carries a real Origin and ``Origin: null`` is simply refused), then the
    env switch."""
    if not origin_allowed(request):
        return _refused()
    if not jobs_mod.jobs_enabled():
        return _disabled(request)
    return None


# --- pages ----------------------------------------------------------------------------------------

@router.get("/jobs", response_class=HTMLResponse)
def jobs_page(request: Request, conn: Conn) -> HTMLResponse:
    return page(request, conn, notice=_flash(request))


@router.get("/jobs/panel", response_class=HTMLResponse)
def jobs_panel(request: Request, conn: Conn) -> HTMLResponse:
    return _fragment(request, "jobs.html", "panel", j=panel_context(request, conn))


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_page(request: Request, conn: Conn, job_id: str) -> HTMLResponse:
    jid = _job_id(job_id)
    job = store.get_job(conn, jid) if jid is not None else None
    if job is None:
        return _error(request, 404, "Job not found", "No job has this id. Open Jobs to see the queue.")
    return render(request, "job.html", active="jobs", page_title=f"Job #{job.id}", job=job_view(job),
                  tail=tail_view(request, job), notice=_flash(request))


@router.get("/jobs/{job_id}/tail", response_class=HTMLResponse)
def job_tail(request: Request, conn: Conn, job_id: str) -> HTMLResponse:
    jid = _job_id(job_id)
    job = store.get_job(conn, jid) if jid is not None else None
    if job is None:
        return HTMLResponse("", status_code=404)
    return _fragment(request, "job.html", "tail", tail=tail_view(request, job))


FLASH = (("queued", "Job #{} queued. It starts as soon as the run lock is free.", "pos"),
         ("cancelled", "Job #{} cancelled.", "mute"),
         ("stopping", "Stopping job #{}. It shows as cancelled once the process has exited.", "info"))


def _flash(request: Request) -> tuple[str, str] | None:
    """One-shot message after a redirect (the id in the query string is validated, never echoed raw)."""
    for key, text, tone in FLASH:
        jid = _job_id(request.query_params.get(key, ""))
        if jid is not None:
            return (tone, text.format(jid))
    return None


# --- actions ----------------------------------------------------------------------------------------

@router.post("/jobs", response_class=HTMLResponse)
def enqueue(request: Request, conn: Conn, kind: Annotated[str, Form()] = "",
            ticker: Annotated[str, Form()] = "", date: Annotated[str, Form()] = "") -> Response:
    if (blocked := _guard(request)) is not None:
        return blocked
    app = request.app
    now = app.state.now()
    values = {"kind": kind.strip()[:20], "ticker": ticker.strip().upper()[:40], "date": date.strip()[:20]}
    try:
        params = jobs_mod.validate(kind, ticker, date, now=now)
        with _enqueue_lock:
            jobs_mod.check_capacity(conn, getattr(app.state, "jobs_last_enqueue", None), now)
            job_id = jobs_mod.enqueue(conn, kind.strip(), params, app.state.fork_home)
            app.state.jobs_last_enqueue = now
    except jobs_mod.JobError as exc:
        return page(request, conn, status_code=exc.status, notice=("neg", str(exc)), values=values, field=exc.field)
    worker = getattr(app.state, "job_worker", None)
    if worker is not None:
        worker.wake()
    return RedirectResponse(f"/jobs?queued={job_id}", status_code=303)


_enqueue_lock = threading.Lock()


@router.post("/jobs/{job_id}/cancel", response_class=HTMLResponse)
def cancel(request: Request, conn: Conn, job_id: str, next: Annotated[str, Form()] = "") -> Response:
    if (blocked := _guard(request)) is not None:
        return blocked
    jid = _job_id(job_id)
    job = store.get_job(conn, jid) if jid is not None else None
    if job is None:
        return _error(request, 404, "Job not found", "No job has this id. Open Jobs to see the queue.")
    where = f"/jobs/{job.id}" if next == "detail" else "/jobs"
    if job.status == "queued":
        if jobs_mod.cancel_queued(conn, job.id):
            return RedirectResponse(f"{where}?cancelled={job.id}", status_code=303)
        job = store.get_job(conn, job.id) or job   # claimed a moment ago: fall through to running
    if job.status == "running":
        worker = getattr(request.app.state, "job_worker", None)
        if worker is not None and worker.request_cancel(job.id):
            return RedirectResponse(f"{where}?stopping={job.id}", status_code=303)
        return _error(request, 409, "Cannot cancel this job",
                      "This job is not running under this dashboard, so it cannot be stopped from here.")
    if job.status == "cancelled":
        return RedirectResponse(f"{where}?cancelled={job.id}", status_code=303)
    return _error(request, 409, "Job already finished",
                  f"Job #{job.id} is {job.status}, so there is nothing to cancel.")
