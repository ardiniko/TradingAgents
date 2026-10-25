"""T4.4 scans pages: list + detail, pagination, escaping of untrusted narratives, file links."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import scan as scan_mod, store
from tradingagents.fork.dashboard.app import create_app

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
XSS = '<script>alert("x")</script><img src=x onerror=alert(1)>'


def iso(delta: timedelta) -> str:
    return (NOW + delta).strftime("%Y-%m-%dT%H:%M:%S")


def row(position, symbol, **over):
    base = {"position": position, "symbol": symbol, "asset_class": "stock", "sources": ["apewisdom"],
            "mentions": 100, "mentions_24h_ago": 40, "mentions_delta": 60, "ape_rank": position,
            "ape_score": 0.5, "x_rank": None, "x_score": 0.0, "score": 0.3, "narrative": ""}
    return {**base, **over}


SOURCES = {
    "apewisdom": {"status": "ok", "reason": None, "wall_ms": 900, "usage": {}},
    "stocktwits": scan_mod.STOCKTWITS_NOTE,
    "grok_x": {"status": "ok", "reason": None, "wall_ms": 41000,
               "usage": {"input_tokens": 1200, "output_tokens": 340, "wall_ms": 41000}},
}


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def db(tmp_path):
    return tmp_path / "decisions.db"


@pytest.fixture
def client(db, home):
    app = create_app(db_path=db, fork_home=home, results_dir=home / "logs", now=lambda: NOW)
    return TestClient(app, base_url="http://127.0.0.1")


def add_scan(db, rows, **kw):
    conn = store.connect(db)
    try:
        scan = {"generated_at": kw.pop("at", iso(-timedelta(hours=3))), "top": 5,
                "degraded": kw.pop("degraded", False), "degraded_reasons": kw.pop("reasons", {}),
                "sources": kw.pop("sources", SOURCES), "rows": rows}
        return store.add_scan(conn, scan, **kw)
    finally:
        conn.close()


def test_list_empty_state(client):
    html = client.get("/scans").text
    assert "No scans yet" in html


def test_list_shows_sources_degraded_rows_and_usage(client, db):
    add_scan(db, [row(1, "PLTR"), row(2, "SOFI")], degraded=True, reasons={"grok_x": "quota"},
             usage={"input_tokens": 1200, "output_tokens": 340, "wall_ms": 41000})
    html = client.get("/scans").text
    assert "apewisdom" in html and "grok_x" in html and "stocktwits" in html
    assert "not used" in html or "not_used" in html
    assert "degraded" in html and "quota" in html
    assert "1.5k" in html          # 1200 + 340 tokens
    assert "41s" in html           # grok wall time
    assert 'href="/scans/1"' in html


def test_list_paginates(client, db):
    for i in range(23):
        add_scan(db, [row(1, "AAA")], at=iso(-timedelta(hours=i + 1)))
    page1 = client.get("/scans").text
    page2 = client.get("/scans?page=2").text
    assert page1.count('href="/scans/') == 20 and "Older" in page1
    assert page2.count('href="/scans/') == 3 and "Newer" in page2
    # junk and out-of-range pages never 500
    assert client.get("/scans?page=abc").status_code == 200
    assert client.get("/scans?page=-4").status_code == 200
    assert client.get("/scans?page=999").status_code == 200


def test_detail_full_table_and_links(client, db):
    add_scan(db, [row(1, "PLTR", sources=["apewisdom", "grok_x"], mentions=412, mentions_24h_ago=300,
                      mentions_delta=112, ape_rank=3, x_rank=2, score=0.91, narrative="Earnings chatter"),
                  row(2, "ZEC-USD", asset_class="crypto", sources=["grok_x"], mentions=0, mentions_24h_ago=None,
                      mentions_delta=None, ape_rank=None, x_rank=5, score=-0.2)])
    html = client.get("/scans/1").text
    assert 'href="/tickers/PLTR"' in html and 'href="/tickers/ZEC-USD"' in html
    for text in ("412", "300", "+112", "Earnings chatter"):
        assert text in html
    assert "<svg" in html and 'style="' not in html   # score bar is SVG, never inline style
    assert "<blockquote" in html
    assert scan_mod.RANKING_FORMULA.split(";")[0] in html


def test_detail_reads_ranking_and_marks_unknown_class_from_scan_file(client, db, home):
    out = home / "scans"
    out.mkdir()
    (out / "s.json").write_text(json.dumps({
        "ranking": "custom formula v9", "analyses": [{"symbol": "HYPE", "status": "skipped",
                                                      "skipped": "unknown_asset_class"}]}))
    (out / "s.md").write_text("# scan\n")
    add_scan(db, [row(1, "HYPE", asset_class="unknown", sources=["grok_x"]), row(2, "AAPL")],
             json_path=str(out / "s.json"), md_path=str(out / "s.md"))
    html = client.get("/scans/1").text
    assert "custom formula v9" in html
    assert "unknown class" in html
    assert 'href="/scans/1/file/md"' in html and 'href="/scans/1/file/json"' in html
    assert client.get("/scans/1/file/md").text == "# scan\n"
    res = client.get("/scans/1/file/json")
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/plain")


def test_file_links_absent_when_files_missing_and_paths_confined(client, db, home, tmp_path):
    outside = tmp_path / "secret.md"
    outside.write_text("top secret")
    add_scan(db, [row(1, "AAPL")], md_path=str(outside), json_path=str(home / "scans" / "nope.json"))
    html = client.get("/scans/1").text
    assert "/file/md" not in html and "/file/json" not in html
    assert client.get("/scans/1/file/md").status_code == 404      # outside the scans dir
    assert client.get("/scans/1/file/json").status_code == 404    # missing
    assert client.get("/scans/1/file/exe").status_code == 404


def test_detail_unknown_or_malformed_id_is_404(client, db):
    add_scan(db, [row(1, "AAPL")])
    assert client.get("/scans/999").status_code == 404
    assert client.get("/scans/abc").status_code == 404
    assert client.get("/scans/1").status_code == 200


def test_narrative_and_symbol_xss_are_escaped(client, db):
    add_scan(db, [row(1, "PLTR", narrative=XSS, sources=["grok_x", "<b>evil</b>"])],
             reasons={"grok_x": XSS}, degraded=True)
    for url in ("/scans/1", "/scans"):
        html = client.get(url).text
        assert "<script>alert" not in html
        assert "<img src=x" not in html
        assert "<b>evil</b>" not in html
    assert "&lt;script&gt;" in client.get("/scans/1").text


def test_malformed_stored_data_never_500s(client, db):
    conn = store.connect(db)
    conn.execute("INSERT INTO scans (created_at, top_n, degraded, degraded_reasons, sources, items) "
                 "VALUES (?,?,?,?,?,?)",
                 (iso(-timedelta(hours=1)), None, 0, '["not","a","dict"]', '"str"', '[1, "x", {"symbol": 5}]'))
    conn.commit()
    conn.close()
    assert client.get("/scans").status_code == 200
    assert client.get("/scans/1").status_code == 200
