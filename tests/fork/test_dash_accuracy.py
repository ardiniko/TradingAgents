"""T5.2: the /accuracy page: forward-scoring stats by horizon, groups, shadow A/B, curve, safety."""

import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import store
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.routes import accuracy as acc

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
BASE = datetime(2026, 8, 1).date()


@pytest.fixture
def db(tmp_path):
    return tmp_path / "decisions.db"


@pytest.fixture
def client(db, tmp_path):
    app = create_app(db_path=db, fork_home=tmp_path / "home", results_dir=tmp_path / "r", now=lambda: NOW)
    return TestClient(app, base_url="http://127.0.0.1")


@pytest.fixture
def conn(db):
    c = store.connect(db)
    yield c
    c.close()


def pm(provider, model):
    return {"portfolio_manager": {"provider": provider, "model": model}}


def seed(conn, i, *, rating="Buy", excess=0.02, ret=None, bench=0.0, hit="auto", horizon=5, shadow=False,
         ticker="NVDA", asset_class="us_equity", role_map=None):
    run = store.start_run(conn, "daily", "cli", started_at="2026-08-01T00:00:00")
    did = store.add_decision(conn, run_id=run, ticker=ticker, trade_date=(BASE + timedelta(days=i)).isoformat(),
                             rating=rating, asset_class=asset_class, shadow=shadow,
                             role_map=role_map or pm("chatgpt", "gpt-6.1-sol"))
    spec = (role_map or pm("chatgpt", "gpt-6.1-sol")).get("portfolio_manager")
    if isinstance(spec, dict) and spec.get("provider"):   # T5.7: attribution reads role_calls, not role_map
        role = "portfolio_manager_shadow" if shadow else "portfolio_manager"
        store.add_role_calls(conn, run, {"roles": {role: {"provider": spec["provider"], "model": spec.get("model"),
                                                          "calls": 1}}}, decision_id=did, ticker=ticker)
    elif isinstance(spec, str) and ":" in spec:
        provider, model = spec.split(":", 1)
        store.add_role_calls(conn, run, {"roles": {"portfolio_manager": {"provider": provider, "model": model,
                                                                         "calls": 1}}}, decision_id=did, ticker=ticker)
    if hit == "auto":
        hit = acc_hit(rating, excess)
    store.add_settlement(conn, decision_id=did, horizon_days=horizon, close_at_decision=100.0,
                         close_at_horizon=101.0, ret=(bench + excess) if ret is None else ret, bench_ticker="SPY",
                         bench_ret=bench, excess=excess, hit=hit, settled_at=f"2026-10-0{1 + i % 9}T00:00:00")
    return did


def acc_hit(rating, excess):
    from tradingagents.fork.scoring import is_hit

    return is_hit(rating, excess)


def text(html, anchor):
    """The inner HTML of the section with id ``anchor`` (cards are <section id=...>)."""
    m = re.search(rf'<section[^>]*id="{anchor}".*?</section>', html, re.S)
    assert m, f"no section #{anchor}"
    return m.group(0)


def plain(fragment):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip()


# --- parameter validation -----------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["2", "0", "-5", "abc", "5.0", "100", "5;"])
def test_bad_horizon_is_422(client, raw):
    r = client.get("/accuracy", params={"horizon": raw})
    assert r.status_code == 422
    assert "Invalid horizon" in r.text


@pytest.mark.parametrize("horizon", [1, 5, 20])
def test_good_horizons_render(client, horizon):
    r = client.get(f"/accuracy?horizon={horizon}")
    assert r.status_code == 200
    assert f'href="/accuracy?horizon={horizon}" aria-current="true"' in r.text


def test_default_horizon_is_five(client):
    assert 'href="/accuracy?horizon=5" aria-current="true"' in client.get("/accuracy").text


def test_parse_horizon():
    assert acc.parse_horizon(None) == 5
    assert acc.parse_horizon(" 20 ") == 20
    assert acc.parse_horizon("3") is None


# --- empty state and the forward-scoring note ---------------------------------------------------

def test_empty_state_and_note(client):
    html = client.get("/accuracy?horizon=20").text
    assert "Forward scoring only. Historical backtests are contaminated (the model knows the future)" in html
    assert "No settled decisions at this horizon yet" in html
    assert "tradingagents settle" in html
    assert 'id="headline"' not in html
    assert "<nav" in html and 'aria-current="page"' in html


def test_note_present_with_data(client, conn):
    seed(conn, 0)
    assert "Historical backtests are contaminated" in client.get("/accuracy").text


def test_other_horizon_data_does_not_leak(client, conn):
    seed(conn, 0, horizon=1)
    assert "No settled decisions at this horizon yet" in client.get("/accuracy?horizon=5").text
    assert 'id="headline"' in client.get("/accuracy?horizon=1").text


# --- headline stats -----------------------------------------------------------------------------

def test_headline_numbers(client, conn):
    seed(conn, 0, rating="Buy", excess=0.04, bench=0.01)       # hit
    seed(conn, 1, rating="Buy", excess=-0.02, bench=0.01)      # miss
    seed(conn, 2, rating="Sell", excess=-0.03, bench=0.01)     # hit
    seed(conn, 3, rating="Hold", excess=0.05, bench=0.01)      # miss
    head = plain(text(client.get("/accuracy?horizon=5").text, "headline"))
    assert "Settled decisions 4" in head
    assert "50.0%" in head and "2 of 4 judged" in head
    assert "+1.00%" in head            # mean excess (0.04 - 0.02 - 0.03 + 0.05) / 4
    assert "+1.75%" in head or "+2.00%" in head or "+0.75%" in head   # mean return, bench in subtitle
    assert "not significant" in head   # n < 20


def test_summarise_skips_nulls_and_unjudged():
    rows = [{"hit": True, "excess": 0.02, "ret": 0.03, "bench_ret": 0.01},
            {"hit": None, "excess": None, "ret": None, "bench_ret": None},
            {"hit": False, "excess": -0.01, "ret": 0.0, "bench_ret": 0.01}]
    s = acc.summarise(rows)
    assert (s["n"], s["judged"], s["hits"]) == (3, 2, 1)
    assert s["hit_rate"] == 0.5
    assert s["mean_excess"] == pytest.approx(0.005)
    assert s["weak"] is True


def test_summarise_empty():
    s = acc.summarise([])
    assert s["hit_rate"] is None and s["mean_excess"] is None and s["n"] == 0


def test_significance_threshold(client, conn):
    for i in range(20):
        seed(conn, i, ticker="AAPL", asset_class="us_etf", role_map=pm("claude_code", "opus"))
    seed(conn, 30, role_map=pm("chatgpt", "gpt-6.1-sol"))
    html = client.get("/accuracy").text
    big = re.search(r'<tr class="grow"[^>]*data-group="claude_code:opus".*?</tr>', html, re.S)
    assert big, "20 settled decisions are significant (no grow-weak class)"
    small = re.search(r'<tr class="grow grow-weak"[^>]*data-group="chatgpt:gpt-6.1-sol".*?</tr>', html, re.S)
    assert small and "not significant" in small.group(0)
    assert "not significant" not in big.group(0)


# --- groups -------------------------------------------------------------------------------------

def test_groups_by_provider_class_rating(client, conn):
    seed(conn, 0, role_map=pm("chatgpt", "gpt-6.1-sol"), asset_class="us_equity", rating="Buy")
    seed(conn, 1, role_map=pm("chatgpt", "gpt-6.1-sol"), asset_class="crypto", rating="Overweight", ticker="BTC-USD")
    seed(conn, 2, role_map=pm("claude_code", "opus"), asset_class="us_equity", rating="Underweight", excess=-0.01)
    seed(conn, 3, role_map={"portfolio_manager": "grok_build:grok-4.7"}, rating="Hold", excess=0.001)
    seed(conn, 4, role_map={"analysts": 1}, rating="Weird", excess=0.0, hit=None, asset_class="")
    html = client.get("/accuracy").text
    provider = plain(text(html, "by-provider"))
    assert "chatgpt:gpt-6.1-sol" in provider and "claude_code:opus" in provider and "grok_build:grok-4.7" in provider
    assert 'data-group="unknown"' in html
    row = re.search(r'data-group="chatgpt:gpt-6.1-sol".*?</tr>', html, re.S).group(0)
    assert 'data-cell="n">2<' in row
    cls = plain(text(html, "by-class"))
    assert "us_equity" in cls and "crypto" in cls and "unknown" in cls
    rating = text(html, "by-rating")
    for label in ("Buy / Overweight", "Hold", "Sell / Underweight", "Other"):
        assert f'data-group="{label}"' in rating
    assert rating.index("Buy / Overweight") < rating.index('data-group="Hold"') < rating.index("Sell / Underweight")


def test_pm_label_shapes():
    assert acc.pm_label({"portfolio_manager": {"provider": "a", "model": "b"}}) == "a:b"
    assert acc.pm_label({"portfolio_manager": {"provider": "a"}}) == "a"
    assert acc.pm_label({"portfolio_manager": "x:y"}) == "x:y"
    assert acc.pm_label('{"portfolio_manager": "x:y"}') == "x:y"
    for bad in (None, {}, [], "nope", {"portfolio_manager": 3}, {"portfolio_manager": {"model": "m"}}):
        assert acc.pm_label(bad) == "unknown"


def test_bucket():
    assert [acc.bucket(r) for r in ("Buy", "overweight", "HOLD", "Sell", "Underweight", None, "x")] == [
        "Buy / Overweight", "Buy / Overweight", "Hold", "Sell / Underweight", "Sell / Underweight", "Other", "Other"]


# --- shadow isolation ---------------------------------------------------------------------------

def test_shadow_never_in_main_stats(client, conn):
    seed(conn, 0, excess=0.10, role_map=pm("chatgpt", "gpt-6.1-sol"))
    seed(conn, 1, excess=-0.50, shadow=True, role_map=pm("claude_code", "opus"), ticker="SHADOWTK")
    seed(conn, 2, excess=-0.50, shadow=True, role_map=pm("claude_code", "opus"), ticker="SHADOWTK")
    html = client.get("/accuracy").text
    head = plain(text(html, "headline"))
    assert "Settled decisions 1" in head and "+10.00%" in head
    for anchor in ("by-provider", "by-rating", "by-class", "curve", "latest"):
        frag = text(html, anchor)
        assert "claude_code:opus" not in frag and "SHADOWTK" not in frag
    ab = plain(text(html, "ab"))
    assert "No paired decisions" in ab   # T5.7: unpaired shadow rows are excluded from the A/B card


def test_shadow_only_state(client, conn):
    seed(conn, 0, shadow=True, role_map=pm("claude_code", "opus"))
    html = client.get("/accuracy").text
    assert "No settled main decisions at this horizon yet" in html
    assert 'id="headline"' not in html
    assert "No paired decisions" in html


def test_ab_empty_hint(client, conn):
    seed(conn, 0)
    assert "No shadow decisions settled" in client.get("/accuracy").text


# --- curve --------------------------------------------------------------------------------------

def test_curve_server_side_svg_no_script(client, conn):
    for i, x in enumerate([0.02, -0.01, 0.03, 0.01]):
        seed(conn, i, excess=x)
    html = client.get("/accuracy").text
    frag = text(html, "curve")
    assert "<polyline" in frag and "<polygon" in frag and "<script" not in frag
    assert "+0.05%" not in frag and "+5.00%" in frag     # cumulative 0.02-0.01+0.03+0.01
    assert "<script" not in html.replace('<script src="/static/vendor/htmx.min.js"', "")


def test_curve_view_math():
    rows = [{"id": i, "trade_date": f"2026-08-0{i + 1}", "excess": x} for i, x in enumerate([0.02, -0.04])]
    v = acc.curve_view(rows)
    assert v["final"] == "-2.00%" and v["tone"] == "neg" and v["n"] == 2
    assert v["peak"] == "+2.00%" and v["trough"] == "-2.00%"
    coords = [tuple(map(float, p.split(","))) for p in v["line"].split()]
    assert all(0 <= x <= v["w"] and 0 <= y <= v["h"] for x, y in coords)
    assert acc.curve_view(rows[:1]) is None
    assert acc.curve_view([{"id": 1, "trade_date": "2026-08-01", "excess": None}] * 3) is None


def test_curve_flat_zero_does_not_divide_by_zero():
    rows = [{"id": i, "trade_date": f"2026-08-0{i + 1}", "excess": 0.0} for i in range(3)]
    assert acc.curve_view(rows)["final"] == "+0.00%"


def test_curve_needs_two_points(client, conn):
    seed(conn, 0)
    assert "Not enough settled calls to draw a curve" in client.get("/accuracy").text


# --- latest table -------------------------------------------------------------------------------

def test_latest_is_capped_linked_and_main_only(client, conn):
    for i in range(25):
        seed(conn, i, ticker="BRK.B" if i == 24 else "NVDA")
    seed(conn, 26, shadow=True, ticker="SHADOWTK")
    html = client.get("/accuracy").text
    frag = text(html, "latest")
    assert frag.count("data-settlement=") == 20
    assert 'href="/tickers/NVDA"' in frag and 'href="/tickers/BRK.B"' in frag
    assert re.search(r'href="/runs/\d+"', frag)
    assert "SHADOWTK" not in frag


def test_latest_ticker_link_is_encoded(client, conn):
    seed(conn, 0, ticker="^GSPC")
    assert 'href="/tickers/%5EGSPC"' in client.get("/accuracy").text


# --- safety -------------------------------------------------------------------------------------

def test_xss_in_db_text_is_escaped(client, conn):
    evil = '<script>alert(1)</script>'
    seed(conn, 0, ticker="<img src=x onerror=alert(1)>", asset_class=evil, rating=evil,
         role_map={"portfolio_manager": {"provider": evil, "model": '"><svg onload=alert(2)>'}})
    html = client.get("/accuracy").text
    assert evil not in html
    assert "<img src=x" not in html and "<svg onload" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_handles_malformed_values(client, conn):
    did = seed(conn, 0)
    conn.execute("DROP TRIGGER IF EXISTS settlements_no_update")
    conn.execute("UPDATE settlements SET excess = NULL, ret = NULL, bench_ret = NULL, hit = NULL WHERE decision_id = ?",
                 (did,))
    r = client.get("/accuracy")
    assert r.status_code == 200
    assert "n/a" in r.text


def test_security_headers_and_no_external_refs(client, conn):
    seed(conn, 0)
    r = client.get("/accuracy")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert "style=" not in r.text
    assert not re.search(r'(?:src|href)="https?://', r.text)
    assert 'href="/static/css/accuracy.css"' in r.text
