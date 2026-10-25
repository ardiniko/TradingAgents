"""T4.3 report viewer: listing, report resolution, safe markdown, and the guarded file route."""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import store
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.routes import reports as reports_mod

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
FILE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
            "script-src 'none'; sandbox")

SECTION_FILES = {
    "1_analysts/market.md": "## Market view\n\nTrend is **up** above the 50-day line.",
    "1_analysts/sentiment.md": "Retail chatter is warm.",
    "1_analysts/news.md": "- Earnings beat\n- New product line",
    "1_analysts/fundamentals.md": "| Metric | Value |\n|---|---|\n| P/E | 31 |",
    "2_research/bull.md": "Bull: demand outruns supply.",
    "2_research/bear.md": "Bear: the multiple is rich.",
    "2_research/manager.md": "Manager: lean long.",
    "3_trading/trader.md": "Trader: buy a starter position.",
    "4_risk/aggressive.md": "Aggressive: size up.",
    "4_risk/conservative.md": "Conservative: size down.",
    "4_risk/neutral.md": "Neutral: hold size.",
    "5_portfolio/decision.md": "**Rating**: Buy\n\nFinal call: accumulate.",
}


def local_stamp(moment: datetime) -> str:
    """Report dir stamps are naive local time, like ``default_report_path``."""
    return moment.astimezone().strftime("%Y%m%d_%H%M%S")


def make_report(results: Path, ticker: str, moment: datetime, files: dict | None = None,
                html: str | None = "<html><body><h1>Original</h1></body></html>") -> Path:
    """Write a fake saved report tree (what ``write_report_tree`` produces) and return its dir."""
    root = results / "reports" / f"{ticker}_{local_stamp(moment)}"
    for rel, text in (SECTION_FILES if files is None else files).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    root.mkdir(parents=True, exist_ok=True)
    (root / "complete_report.md").write_text(f"# Trading Analysis Report: {ticker}\n", encoding="utf-8")
    if html is not None:
        (root / "complete_report.html").write_text(html, encoding="utf-8")
    return root


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


@pytest.fixture
def env(tmp_path):
    results = tmp_path / "results"
    results.mkdir()
    db = tmp_path / "decisions.db"
    home = tmp_path / "home"
    home.mkdir()
    app = create_app(db_path=db, fork_home=home, results_dir=results, now=lambda: NOW)
    client = TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=True)
    conn = store.connect(db)
    run = store.start_run(conn, "analysis", "cli", started_at=iso(NOW - timedelta(hours=9)))
    yield type("Env", (), {"results": results, "client": client, "conn": conn, "run": run, "tmp": tmp_path})
    conn.close()


def add_decision(env, ticker="NVDA", at=NOW - timedelta(hours=5), rating="Buy", report_path=None):
    return store.add_decision(env.conn, run_id=env.run, ticker=ticker, trade_date="2026-10-26",
                              rating=rating, thesis="t", decided_at=iso(at), report_path=report_path)


# --- /reports ------------------------------------------------------------------------------------

def test_reports_empty_state(env):
    r = env.client.get("/reports")
    assert r.status_code == 200
    assert "No saved reports" in r.text


def test_reports_lists_newest_first_with_size_and_decision_link(env):
    older = make_report(env.results, "AAPL", NOW - timedelta(hours=30))
    newer = make_report(env.results, "NVDA", NOW - timedelta(hours=4, minutes=50))
    did = add_decision(env, "NVDA", NOW - timedelta(hours=5))
    body = env.client.get("/reports").text
    assert body.index(newer.name) < body.index(older.name)
    assert f'href="/decisions/{did}/report"' in body
    assert f'href="/reports/view/{older.name}"' in body
    assert body.count("/decisions/") == 1   # AAPL has no decision
    assert " KB" in body or " B<" in body


def test_reports_decision_must_precede_report_within_window(env):
    make_report(env.results, "NVDA", NOW - timedelta(hours=4))
    add_decision(env, "NVDA", NOW - timedelta(hours=11))      # too old: outside 6 h
    add_decision(env, "NVDA", NOW - timedelta(hours=1))       # after the report
    assert "/decisions/" not in env.client.get("/reports").text


def test_reports_picks_closest_decision_before_report(env):
    make_report(env.results, "NVDA", NOW - timedelta(hours=2))
    add_decision(env, "NVDA", NOW - timedelta(hours=5))
    near = add_decision(env, "NVDA", NOW - timedelta(hours=3))
    body = env.client.get("/reports").text
    assert f'href="/decisions/{near}/report"' in body


def test_reports_paginates(env):
    for i in range(30):
        make_report(env.results, "NVDA", NOW - timedelta(days=1, minutes=i))
    first = env.client.get("/reports").text
    second = env.client.get("/reports?page=2").text
    assert first.count('class="report-row"') == 25
    assert second.count('class="report-row"') == 5
    assert 'rel="next"' in first and 'rel="prev"' in second
    assert env.client.get("/reports?page=abc").status_code == 200
    assert env.client.get("/reports?page=999").status_code == 200


def test_reports_ignores_foreign_entries(env):
    (env.results / "reports").mkdir()
    (env.results / "reports" / "notes.txt").write_text("x")
    (env.results / "reports" / "weird dir").mkdir()
    (env.results / "reports" / "NVDA_notastamp").mkdir()
    assert "No saved reports" in env.client.get("/reports").text


# --- /decisions/{id}/report resolution ---------------------------------------------------------------

def test_decision_report_renders_all_sections(env):
    did = add_decision(env, "NVDA", NOW - timedelta(hours=5))
    make_report(env.results, "NVDA", NOW - timedelta(hours=4, minutes=55))
    r = env.client.get(f"/decisions/{did}/report")
    assert r.status_code == 200
    body = r.text
    for label in ("Market analyst", "Sentiment analyst", "News analyst", "Fundamentals analyst",
                  "Bull researcher", "Bear researcher", "Research manager", "Trader",
                  "Aggressive analyst", "Conservative analyst", "Neutral analyst", "Portfolio manager"):
        assert label in body
    assert body.count("<details") >= 12
    assert "<strong>up</strong>" in body          # markdown rendered
    assert "<table>" in body and "<td>31</td>" in body
    assert 'class="toc"' in body and 'href="#sec-market"' in body and 'id="sec-market"' in body
    assert "Buy" in body
    # original HTML is offered in a sandboxed iframe
    assert '<iframe' in body and 'sandbox' in body
    assert "/reports/file/reports/NVDA_" in body and "complete_report.html" in body


def test_resolution_prefers_newest_dir_within_window(env):
    did = add_decision(env, "NVDA", NOW - timedelta(hours=5))
    early = make_report(env.results, "NVDA", NOW - timedelta(hours=4, minutes=59),
                        files={"5_portfolio/decision.md": "EARLY"})
    late = make_report(env.results, "NVDA", NOW - timedelta(hours=3),
                       files={"5_portfolio/decision.md": "LATE"})
    make_report(env.results, "NVDA", NOW - timedelta(hours=5, minutes=-361),   # 6 h 1 m after: outside
                files={"5_portfolio/decision.md": "TOO LATE"})
    make_report(env.results, "NVDA", NOW - timedelta(hours=6),                  # before the decision
                files={"5_portfolio/decision.md": "BEFORE"})
    make_report(env.results, "AAPL", NOW - timedelta(hours=2),
                files={"5_portfolio/decision.md": "OTHER TICKER"})
    body = env.client.get(f"/decisions/{did}/report").text
    assert "LATE" in body
    for text in ("EARLY", "TOO LATE", "BEFORE", "OTHER TICKER"):
        assert text not in body
    assert early.name not in body and late.name in body


def test_resolution_accepts_a_report_stamped_in_the_same_second(env):
    at = datetime(2026, 10, 26, 7, 14, 59, 900000, tzinfo=UTC)
    did = store.add_decision(env.conn, run_id=env.run, ticker="NVDA", trade_date="2026-10-26", rating="Buy",
                             decided_at=iso(at.replace(microsecond=0)))
    make_report(env.results, "NVDA", at, files={"5_portfolio/decision.md": "SAME SECOND"})
    assert "SAME SECOND" in env.client.get(f"/decisions/{did}/report").text


def test_fallback_to_run_dir_state_log(env):
    run_dir = env.results / "NVDA" / "2026-10-26"
    run_dir.mkdir(parents=True)
    log = {"company_of_interest": "NVDA", "trade_date": "2026-10-26",
           "market_report": "Market from **log**", "sentiment_report": "", "news_report": "News from log",
           "fundamentals_report": "Fundamentals from log",
           "investment_debate_state": {"bull_history": "Bull log", "bear_history": "Bear log"},
           "investment_plan": "Plan log", "trader_investment_plan": "Trader log",
           "risk_debate_state": {"aggressive_history": "Agg log", "conservative_history": "Con log",
                                 "neutral_history": "Neu log"},
           "final_trade_decision": "Final log"}
    (run_dir / "full_states_log_2026-10-26.json").write_text(json.dumps(log), encoding="utf-8")
    did = add_decision(env, "NVDA", report_path=str(run_dir))
    r = env.client.get(f"/decisions/{did}/report")
    assert r.status_code == 200
    assert "Market from <strong>log</strong>" in r.text and "Final log" in r.text
    assert "Run state log" in r.text
    assert "Sentiment analyst" not in r.text   # empty sections are skipped
    assert "<iframe" not in r.text


def test_fallback_to_ticker_logs_dir(env):
    run_dir = env.results / "NVDA" / "2026-10-26"
    run_dir.mkdir(parents=True)
    logs = env.results / "NVDA" / "TradingAgentsStrategy_logs"
    logs.mkdir()
    (logs / "full_states_log_2026-10-26.json").write_text(
        json.dumps({"final_trade_decision": "From logs dir"}), encoding="utf-8")
    did = add_decision(env, "NVDA", report_path=str(run_dir))
    assert "From logs dir" in env.client.get(f"/decisions/{did}/report").text


def test_decision_without_any_report_is_an_empty_state(env):
    did = add_decision(env, "NVDA")
    r = env.client.get(f"/decisions/{did}/report")
    assert r.status_code == 200    # T4.9: the decision exists, so not a 404
    assert "not available" in r.text


def test_unknown_decision_is_404(env):
    assert env.client.get("/decisions/999/report").status_code == 404


def test_report_path_outside_results_is_ignored(env):
    outside = env.tmp / "elsewhere"
    outside.mkdir()
    (outside / "full_states_log_2026-10-26.json").write_text(json.dumps({"final_trade_decision": "LEAK"}))
    did = add_decision(env, "NVDA", report_path=str(outside))
    r = env.client.get(f"/decisions/{did}/report")
    assert r.status_code == 200 and "LEAK" not in r.text and "not available" in r.text


def test_corrupt_state_log_is_an_empty_state(env):
    run_dir = env.results / "NVDA" / "2026-10-26"
    run_dir.mkdir(parents=True)
    (run_dir / "full_states_log_2026-10-26.json").write_text("{not json")
    did = add_decision(env, "NVDA", report_path=str(run_dir))
    r = env.client.get(f"/decisions/{did}/report")
    assert r.status_code == 200 and "not available" in r.text


def test_view_saved_report_directly(env):
    root = make_report(env.results, "AAPL", NOW - timedelta(hours=30))
    r = env.client.get(f"/reports/view/{root.name}")
    assert r.status_code == 200 and "Final call: accumulate." in r.text
    assert env.client.get("/reports/view/nope").status_code == 404
    assert env.client.get("/reports/view/..%2F..%2Fetc").status_code == 404


# --- markdown safety -----------------------------------------------------------------------------------

EVIL = ('<script>alert(1)</script>\n\n<img src=x onerror=alert(2)>\n\n[click](javascript:alert(3))\n\n'
        '![pixel](http://evil.example/p.png)\n\n<iframe src="http://evil.example"></iframe>\n\n'
        '`<script>x</script>`')


def test_report_markdown_cannot_inject_markup(env):
    did = add_decision(env, "NVDA")
    make_report(env.results, "NVDA", NOW - timedelta(hours=4, minutes=58),
                files={"5_portfolio/decision.md": EVIL, "1_analysts/market.md": "# <script>x</script> heading"})
    body = env.client.get(f"/decisions/{did}/report").text
    assert "<script>alert" not in body and "<script>x" not in body
    assert "<img" not in body
    assert "&lt;img src=x onerror=alert(2)&gt;" in body      # shown as text, not parsed
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert 'href="javascript:' not in body
    assert "evil.example/p.png" not in body and "pixel" in body   # image became its alt text
    assert body.count("<iframe") == 1   # only our own sandboxed original-HTML frame


def test_safe_results_file_unit_rejects_literal_nul(env, files):
    assert reports_mod.safe_results_file(env.results, "reports/x.html\x00") is None
    assert reports_mod.safe_results_file(env.results, f"reports/{files.name}/notes.txt\x00.png") is None
    assert reports_mod.safe_results_file(env.results, f"reports/{files.name}/notes.txt") is not None


def test_state_log_markdown_is_escaped_too(env):
    run_dir = env.results / "NVDA" / "2026-10-26"
    run_dir.mkdir(parents=True)
    (run_dir / "full_states_log_2026-10-26.json").write_text(
        json.dumps({"final_trade_decision": "<script>alert(9)</script><img src=x onerror=alert(8)>"}))
    did = add_decision(env, "NVDA", report_path=str(run_dir))
    body = env.client.get(f"/decisions/{did}/report").text
    assert "<script>alert(9)" not in body and "<img src=x" not in body


def test_decision_text_is_escaped(env):
    did = add_decision(env, "NVDA", rating="<b>Buy</b>")
    make_report(env.results, "NVDA", NOW - timedelta(hours=4, minutes=58))
    body = env.client.get(f"/decisions/{did}/report").text
    assert "<b>Buy</b>" not in body


def test_render_markdown_unit():
    html = str(reports_mod.render_markdown("<script>x</script> *a*"))
    assert "<script>" not in html and "<em>a</em>" in html
    assert 'rel="noopener noreferrer"' in str(reports_mod.render_markdown("[a](https://example.com)"))
    assert "<img" not in str(reports_mod.render_markdown("![alt text](http://x/y.png)"))
    assert "alt text" in str(reports_mod.render_markdown("![alt text](http://x/y.png)"))


# --- /reports/file ---------------------------------------------------------------------------------------

@pytest.fixture
def files(env):
    root = make_report(env.results, "NVDA", NOW - timedelta(hours=4))
    (root / "data.json").write_text('{"a": 1}')
    (root / "notes.txt").write_text("plain")
    (root / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (root / "run.py").write_text("print(1)")
    (root / "page.svg").write_text("<svg onload=alert(1)></svg>")
    (env.results / "secret.json").write_text('{"top": "secret"}')
    (env.tmp / "outside.txt").write_text("OUTSIDE")
    (env.tmp / "outside.html").write_text("OUTSIDE")
    return root


def rel(root: Path, name: str) -> str:
    return f"/reports/file/reports/{root.name}/{name}"


def test_file_serves_html_with_locked_down_csp(env, files):
    r = env.client.get(rel(files, "complete_report.html"))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["content-security-policy"] == FILE_CSP
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "Original" in r.text


@pytest.mark.parametrize("name, ctype", [("complete_report.md", "text/plain"), ("data.json", "application/json"),
                                         ("notes.txt", "text/plain"), ("chart.png", "image/png")])
def test_file_allowed_types(env, files, name, ctype):
    r = env.client.get(rel(files, name))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(ctype)
    assert r.headers["content-security-policy"].startswith("default-src 'none'")


@pytest.mark.parametrize("name", ["run.py", "page.svg", "missing.html", "5_portfolio", ""])
def test_file_rejects_other_types_missing_and_directories(env, files, name):
    assert env.client.get(rel(files, name)).status_code == 404


def test_file_serves_sibling_of_reports_inside_results(env, files):
    assert env.client.get("/reports/file/secret.json").status_code == 200   # inside results: allowed


TRAVERSAL = [
    "../outside.txt", "../outside.html", "reports/../../outside.txt", "%2e%2e/outside.txt",
    "%2e%2e%2foutside.txt", "..%2foutside.txt", "reports/%2e%2e/%2e%2e/outside.txt",
    "%252e%252e/outside.txt", "..%5coutside.txt", "..\\outside.txt", "reports/..%2f..%2foutside.txt",
    "%2fetc/passwd", "/etc/passwd", "//etc/passwd", "etc/passwd.txt", "%00.html",
    "reports/x.html%00.png", "x.html%00", ".hidden.html", "reports/.%2e/outside.txt",
]


@pytest.mark.parametrize("path", TRAVERSAL)
def test_file_rejects_traversal(env, files, path):
    r = env.client.get("/reports/file/" + path)
    assert r.status_code == 404
    assert "OUTSIDE" not in r.text and "root:" not in r.text


def test_file_rejects_absolute_path_to_real_file(env, files):
    target = env.tmp / "outside.txt"
    assert env.client.get(f"/reports/file/{target}").status_code == 404
    assert env.client.get(f"/reports/file/%2f{str(target).lstrip('/')}").status_code == 404


def test_file_rejects_raw_dotdot_on_the_wire(env, files):
    """Clients normalise ``..`` away, so drive the ASGI route function with an unnormalised path."""
    import asyncio

    app = env.client.app
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/reports/file/../outside.txt", "raw_path": b"/reports/file/../outside.txt",
             "query_string": b"", "headers": [(b"host", b"127.0.0.1")], "http_version": "1.1", "scheme": "http",
             "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 1), "root_path": "", "app": app}
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 404


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_file_rejects_symlink_escapes(env, files):
    (files / "link.txt").symlink_to(env.tmp / "outside.txt")
    (files / "link.html").symlink_to(env.tmp / "outside.html")
    (env.results / "linkdir").symlink_to(env.tmp, target_is_directory=True)
    assert env.client.get(rel(files, "link.txt")).status_code == 404
    assert env.client.get(rel(files, "link.html")).status_code == 404
    assert env.client.get("/reports/file/linkdir/outside.txt").status_code == 404


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_file_follows_symlinks_that_stay_inside(env, files):
    (files / "alias.txt").symlink_to(files / "notes.txt")
    assert env.client.get(rel(files, "alias.txt")).text == "plain"


def test_file_route_missing_results_dir_is_404(tmp_path):
    app = create_app(db_path=tmp_path / "d.db", fork_home=tmp_path, results_dir=tmp_path / "nope", now=lambda: NOW)
    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.get("/reports/file/a.html").status_code == 404
    assert "No saved reports" in client.get("/reports").text


def test_report_pages_carry_normal_security_headers(env, files):
    did = add_decision(env, "NVDA", NOW - timedelta(hours=4, minutes=30))
    r = env.client.get(f"/decisions/{did}/report")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert "<style" not in r.text and ' style="' not in r.text
