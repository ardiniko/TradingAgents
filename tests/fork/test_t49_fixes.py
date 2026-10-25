# ruff: noqa: F811
"""T4.9: dead report links, the unresolvable-report page, integration test isolation, the deadline clock."""

import json
import threading
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.fork.test_daily import MONDAY, env, opts, runs, write_watchlist  # noqa: F401
from tests.fork.test_dash_reports import NOW, iso, make_report
from tests.fork.test_t38_daily_robustness import DAY, _deciding_runner, _hold_lock
from tradingagents.fork import daily, paths, store
from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.app import create_app

pytestmark = pytest.mark.unit


# --- report link / unresolvable report page -------------------------------------------------------

@pytest.fixture
def dash(tmp_path, monkeypatch):
    monkeypatch.setattr(prices, "fetch_bars", lambda *a, **k: [])
    results = tmp_path / "results"
    results.mkdir()
    db, home = tmp_path / "decisions.db", tmp_path / "home"
    home.mkdir()
    app = create_app(db_path=db, fork_home=home, results_dir=results, now=lambda: NOW)
    conn = store.connect(db)
    run = store.start_run(conn, "analysis", "cli", started_at=iso(NOW - timedelta(hours=9)))

    def add(ticker, report_path=None, rating="Buy", thesis="Because reasons."):
        return store.add_decision(conn, run_id=run, ticker=ticker, trade_date="2026-10-26", rating=rating,
                                  thesis=thesis, decided_at=iso(NOW - timedelta(hours=5)),
                                  report_path=report_path)

    yield type("D", (), {"client": TestClient(app, base_url="http://127.0.0.1"), "add": staticmethod(add),
                         "results": results, "tmp": tmp_path})
    conn.close()


def test_unresolvable_decision_report_is_a_styled_200_with_the_decision(dash):
    did = dash.add("NVDA", rating="Sell", thesis="Thesis kept in the DB.")
    r = dash.client.get(f"/decisions/{did}/report")
    assert r.status_code == 200
    assert 'id="report-missing"' in r.text and "not available" in r.text
    assert "Thesis kept in the DB." in r.text and "Sell" in r.text
    assert 'rel="stylesheet"' in r.text    # styled by the normal layout


def test_reason_names_a_temporary_results_dir(dash):
    elsewhere = dash.tmp / "tmp-results" / "NVDA" / "2026-10-26"
    elsewhere.mkdir(parents=True)
    did = dash.add("NVDA", report_path=str(elsewhere))
    text = dash.client.get(f"/decisions/{did}/report").text
    assert "temporary results dir" in text


def test_unknown_decision_is_still_404(dash):
    assert dash.client.get("/decisions/999/report").status_code == 404


def test_ticker_detail_hides_the_link_without_a_report(dash):
    did = dash.add("NVDA")
    html = dash.client.get("/tickers/NVDA/detail").text
    assert 'id="report-link"' not in html and f"/decisions/{did}/report" not in html
    assert 'id="report-missing"' in html and "report not saved" in html


def test_ticker_detail_links_a_saved_report(dash):
    did = dash.add("NVDA")
    make_report(dash.results, "NVDA", NOW - timedelta(hours=4, minutes=55))
    html = dash.client.get("/tickers/NVDA/detail").text
    assert f'id="report-link" href="/decisions/{did}/report"' in html
    assert "report not saved" not in html


def test_ticker_detail_links_a_state_log_report(dash):
    run_dir = dash.results / "NVDA" / "2026-10-26"
    run_dir.mkdir(parents=True)
    (run_dir / "full_states_log_2026-10-26.json").write_text(json.dumps({"final_trade_decision": "ok"}))
    did = dash.add("NVDA", report_path=str(run_dir))
    html = dash.client.get("/tickers/NVDA/detail").text
    assert f'href="/decisions/{did}/report"' in html


def test_report_page_never_inlines_the_original_html(dash):
    did = dash.add("NVDA")
    root = make_report(dash.results, "NVDA", NOW - timedelta(hours=4, minutes=55),
                       html="<html><style>p{color:red}</style><p style='x:y'>INLINE-MARK</p></html>")
    html = dash.client.get(f"/decisions/{did}/report").text
    assert "INLINE-MARK" not in html and "<style" not in html
    assert f'<iframe class="orig-frame" sandbox src="/reports/file/reports/{root.name}/complete_report.html"' in html


# --- deadline clock -----------------------------------------------------------------------------

def test_a_long_lock_wait_consumes_the_deadline_budget(env):
    write_watchlist("NVDA", "AAPL")
    release, held = threading.Event(), threading.Event()
    holder = threading.Thread(target=_hold_lock, args=(release, held))
    holder.start()
    assert held.wait(5)
    threading.Timer(0.5, release.set).start()
    ran = []
    started = time.monotonic()
    try:
        # budget 0.24 s, the lock is held 0.5 s: by the time the lock is ours the budget is gone
        code = daily.run(opts(no_scan=True, trigger="timer", lock_wait_min=0.5, lock_poll=0.05,
                              deadline_min=0.004), now=MONDAY, runner=_deciding_runner(seen=ran))
    finally:
        release.set()
        holder.join()
    assert time.monotonic() - started >= 0.4
    assert code == 0 and ran == []
    [run] = runs()
    assert run.status == "degraded"
    assert [t["status"] for t in run.notes["tickers"]] == ["skipped_deadline", "skipped_deadline"]
    assert "AAPL" in (paths.fork_home() / "digests" / f"{DAY}.md").read_text()

