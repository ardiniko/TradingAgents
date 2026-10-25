"""The daily digest: contents, previous-decision change, escaping (T3.5)."""

import re

import pytest

from tradingagents.fork import digest, health, store

pytestmark = pytest.mark.unit

XSS = '<script>alert("x")</script> thesis & more'


@pytest.fixture
def conn():
    c = store.connect()
    yield c
    c.close()


def _health(grok_ok=True):
    sub = health.SubscriptionHealth
    return health.HealthSnapshot(
        taken_at="2026-10-26T12:00:00", overall_ok=grok_ok,
        subscriptions={"chatgpt": sub(ok=True, logged_in=True), "grok": sub(
            ok=grok_ok, logged_in=grok_ok, expires_at="2026-11-20T00:00:00", error_category=None if grok_ok else "expired")},
        grok_expires_soon=False, warnings=[{"category": "untested_cli_version"}])


def _scan():
    return {"rows": [{"position": i, "symbol": f"S{i}", "sources": ["apewisdom"], "score": 0.5 - i / 100,
                      "narrative": "<b>hot</b>"} for i in range(1, 8)]}


def _seed(conn):
    old = store.start_run(conn, "daily", "cli")
    store.add_decision(conn, run_id=old, ticker="NVDA", trade_date="2026-10-23", rating="Hold", thesis="old")
    store.finish_run(conn, old, "ok")
    run = store.start_run(conn, "daily", "timer")
    d1 = store.add_decision(conn, run_id=run, ticker="NVDA", trade_date="2026-10-26", rating="Buy", thesis=XSS,
                            degraded_flags=["x_unavailable"])
    d2 = store.add_decision(conn, run_id=run, ticker="SPY", trade_date="2026-10-26", rating="Sell", thesis="weak")
    store.add_role_calls(conn, run, _usage(), decision_id=d1, ticker="NVDA")
    return run, d1, d2


def _usage():
    return {"roles": {
        "trader": {"provider": "chatgpt", "model": "m", "calls": 2, "failures": 0, "input_tokens": 100,
                   "output_tokens": 50, "wall_ms": 4000},
        "pm": {"provider": "claude_code", "model": "o", "calls": 1, "failures": 1, "input_tokens": 10,
               "output_tokens": 5, "wall_ms": 61000}}}


def _outcomes(d1, d2):
    return [{"symbol": "NVDA", "source": "watchlist", "status": "degraded", "decision_id": d1, "wall_ms": 125000},
            {"symbol": "SPY", "source": "watchlist", "status": "ok", "decision_id": d2, "wall_ms": 9000},
            {"symbol": "TSLA", "source": "watchlist", "status": "failed", "decision_id": None, "wall_ms": 1000,
             "reason": "no_decision"}]


def _build(conn):
    run, d1, d2 = _seed(conn)
    return run, digest.build(conn, day="2026-10-26", run_id=run, status="degraded", profile="lean",
                             outcomes=_outcomes(d1, d2), scan=_scan(), health=_health())


def test_rows_carry_rating_thesis_change_flags_time(conn):
    _, data = _build(conn)
    nvda, spy, tsla = data["tickers"]
    assert (nvda["rating"], nvda["rating_class"], nvda["change"]) == ("Buy", "pos", "Hold -> Buy")
    assert nvda["flags"] == ["x_unavailable"] and nvda["time"] == "2m05s"
    assert (spy["rating"], spy["rating_class"], spy["change"]) == ("Sell", "neg", "first decision")
    assert tsla["rating"] is None and tsla["status"] == "failed" and "no_decision" in tsla["flags"]


def test_unchanged_rating(conn):
    run = store.start_run(conn, "daily", "cli")
    a = store.add_decision(conn, run_id=run, ticker="QQQ", trade_date="2026-10-23", rating="Hold")
    b = store.add_decision(conn, run_id=run, ticker="QQQ", trade_date="2026-10-26", rating="Hold")
    rows = digest.ticker_rows(conn, [{"symbol": "QQQ", "decision_id": b, "status": "ok"}])
    assert rows[0]["change"] == "unchanged" and a < b


def test_scan_top5_health_and_providers(conn):
    run, data = _build(conn)
    assert [r["symbol"] for r in data["scan_rows"]] == ["S1", "S2", "S3", "S4", "S5"]
    assert any(h["label"] == "grok" and "2026-11-20" in h["value"] for h in data["health"])
    by = {p["provider"]: p for p in data["providers"]}
    assert by["chatgpt"]["calls"] == 2 and by["chatgpt"]["input_tokens"] == 100 and by["chatgpt"]["time"] == "4s"
    assert by["claude_code"]["failures"] == 1 and by["claude_code"]["time"] == "1m01s"


def test_write_digest_files_and_row(conn):
    run, data = _build(conn)
    md, html = digest.write_digest(conn, data, run_id=run)
    assert md.name == "2026-10-26.md" and html.name == "2026-10-26.html" and md.parent.name == "digests"
    row = store.latest_digest(conn)
    assert row.day == "2026-10-26" and row.md_path == str(md) and row.html_path == str(html) and row.run_id == run
    text = md.read_text()
    assert "Daily digest 2026-10-26" in text and "Hold -&gt; Buy" in text and "chatgpt" in text


def test_html_is_escaped_and_self_contained(conn):
    run, data = _build(conn)
    _, html_path = digest.write_digest(conn, data, run_id=run)
    html = html_path.read_text()
    assert "<script" not in html.lower()
    assert "&lt;script&gt;" in html and "&amp; more" in html
    assert "&lt;b&gt;hot&lt;/b&gt;" in html
    assert not re.search(r"(src|href)\s*=\s*[\"']?(https?:)?//", html)
    assert "http://" not in html and "https://" not in html and "<link" not in html
    assert "<style>" in html and "background:var(--bg)" in html


def test_markdown_neutralises_html_and_markup(conn):
    run, data = _build(conn)
    md, _ = digest.write_digest(conn, data, run_id=run)
    text = md.read_text()
    assert "<script>" not in text and "&lt;script&gt;" in text


def test_rating_class_comes_from_a_fixed_map(conn):
    run = store.start_run(conn, "daily", "cli")
    d = store.add_decision(conn, run_id=run, ticker="X", trade_date="2026-10-26", rating='"><script>')
    row = digest.ticker_rows(conn, [{"symbol": "X", "decision_id": d, "status": "ok"}])[0]
    assert row["rating_class"] == "na"
    html = digest.render_html(digest.build(conn, day="2026-10-26", run_id=run, status="ok", profile="lean",
                                           outcomes=[{"symbol": "X", "decision_id": d, "status": "ok"}],
                                           scan=None, health=None))
    assert "<script" not in html.lower()


def test_empty_digest_renders(conn):
    data = digest.build(conn, day="2026-10-26", run_id=None, status="ok", profile="lean", outcomes=[],
                        scan=None, health=None, scan_note="Scan skipped (--no-scan).")
    html, md = digest.render_html(data), digest.render_markdown(data)
    assert "No analyses ran" in html and "Scan skipped" in html and "not checked" in md
