"""T4.5: enqueue, watch and cancel jobs in real (system) Chrome. The worker's command is a fake child."""

import os
import re
import sys
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, expect

from tradingagents.fork import jobs as jobs_mod

pytestmark = pytest.mark.e2e

FAKE = r'''
import sys, time
ticker = sys.argv[1]
print(f"boot {ticker} <b>not bold</b>", flush=True)
if ticker == "SLOW":
    print("slow job started", flush=True)
    time.sleep(120)
for step in (1, 2, 3):
    time.sleep(2.0)
    print(f"step {step} of 3: analysts reporting for {ticker}", flush=True)
print("finished <script>window.__pwned = 1</script>", flush=True)
'''


@pytest.fixture(autouse=True)
def _jobs_enabled(monkeypatch):
    """Jobs are opt-in (T4.10); the worker starts lazily on the first Jobs request, after this runs."""
    monkeypatch.setenv(jobs_mod.ENABLE_ENV, "1")
    monkeypatch.setattr(jobs_mod, "POST_RUN_COOLDOWN", 0.0)


@pytest.fixture
def fake_child(tmp_path, monkeypatch):
    script = tmp_path / "fake_job.py"
    script.write_text(FAKE)

    def build(job):
        ticker = str(job.params.get("ticker", "NONE"))
        return [sys.executable, str(script), ticker], dict(os.environ)

    monkeypatch.setattr(jobs_mod, "build_command", build)


def _watch(page: Page):
    requests, errors = [], []
    page.on("request", lambda r: requests.append(r.url))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    return requests, errors


def _assert_local(requests, errors):
    hosts = {urlparse(u).hostname for u in requests if urlparse(u).scheme in ("http", "https")}
    assert hosts <= {"127.0.0.1"}, hosts
    assert not [u for u in requests if urlparse(u).scheme not in ("http", "https", "data")]
    assert errors == [], errors


def _add(page: Page, ticker: str) -> int:
    page.fill("#job-ticker", ticker)
    with page.expect_navigation() as nav:
        page.click("#job-submit")
    assert nav.value.status == 200, page.locator(".notice").all_text_contents()
    match = re.search(r"queued=(\d+)", page.url)
    assert match, page.url
    return int(match.group(1))


def _row(page: Page, job_id: int):
    return page.locator(f'tr[data-job="{job_id}"]')


def test_enqueue_watch_cancel_and_inspect(page: Page, dash, screenshots, fake_child):
    requests, errors = _watch(page)
    page.goto(dash.url + "/jobs")
    expect(page).to_have_title("Jobs / TradingAgents")
    expect(page.locator("#queue")).to_contain_text("Nothing queued")
    expect(page.locator("#job-date")).to_have_value(re.compile(r"^\d{4}-\d{2}-\d{2}$"))
    expect(page.locator("a[aria-current='page']")).to_have_text("Jobs")

    # an analysis job goes queued -> running -> done while the page polls
    first = _add(page, "nvda")
    expect(page.locator(".notice")).to_contain_text(f"Job #{first} queued")
    # a second submit inside five seconds is refused, with a styled message
    page.fill("#job-ticker", "aapl")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/jobs")) as info:
        page.click("#job-submit")
    assert info.value.status == 429
    expect(page.locator(".notice.tone-neg")).to_contain_text("One job every 5 seconds")
    page.goto(dash.url + "/jobs")
    expect(_row(page, first)).to_contain_text("NVDA on ")
    expect(_row(page, first)).to_have_attribute("data-status", re.compile("queued|running"))
    expect(_row(page, first)).to_have_attribute("data-status", "running", timeout=15_000)
    expect(page.locator("#job-tail")).to_contain_text("boot NVDA", timeout=10_000)
    expect(page.locator("#job-tail")).to_contain_text("step 1 of 3", timeout=10_000)
    expect(_row(page, first)).to_have_attribute("data-status", "done", timeout=20_000)
    expect(page.locator("#job-tail")).to_contain_text("step 3 of 3", timeout=10_000)
    expect(page.locator("#jobs-live")).to_have_attribute("data-active", "no")   # polling has stopped
    # log text is data: printed, never executed
    expect(page.locator("#job-tail")).to_contain_text("<b>not bold</b>")
    expect(page.locator("#job-tail pre b")).to_have_count(0)
    assert page.evaluate("window.__pwned") is None

    # invalid input: 400 and a message in the page, nothing queued
    page.goto(dash.url + "/jobs")
    page.fill("#job-ticker", "")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/jobs")) as info:
        page.click("#job-submit")
    assert info.value.status == 400
    expect(page.locator(".notice.tone-neg")).to_contain_text("Enter a ticker")
    expect(page.locator("#job-ticker")).to_have_attribute("aria-invalid", "true")

    # scan / daily need no ticker: the fields disappear
    page.locator('label[for="kind-scan"]').click()
    expect(page.locator(".jb-analysis")).to_be_hidden()
    page.locator('label[for="kind-analysis"]').click()
    expect(page.locator("#job-ticker")).to_be_visible()

    # a long job can be stopped from the queue
    slow = _add(page, "slow")
    expect(_row(page, slow)).to_have_attribute("data-status", "running", timeout=15_000)
    expect(page.locator("#job-tail")).to_contain_text("slow job started", timeout=10_000)
    page.get_by_role("button", name=f"Cancel job {slow}").click()
    expect(_row(page, slow)).to_have_attribute("data-status", "cancelled", timeout=20_000)
    expect(page.get_by_role("button", name=f"Cancel job {slow}")).to_have_count(0)

    # the next job is picked up, and the page shows it live
    page.wait_for_timeout(5300)
    third = _add(page, "msft")
    expect(_row(page, third)).to_have_attribute("data-status", "running", timeout=15_000)
    expect(page.locator("#job-tail")).to_contain_text("step 1 of 3", timeout=10_000)
    page.screenshot(path=str(screenshots / "jobs.png"), full_page=True)
    expect(_row(page, third)).to_have_attribute("data-status", "done", timeout=20_000)

    # the detail page keeps the log and stops polling
    page.goto(f"{dash.url}/jobs/{first}")
    expect(page.locator("h1")).to_have_text(f"Job #{first}")
    expect(page.locator("#job-tail")).to_contain_text("step 3 of 3")
    expect(page.locator("#job-tail")).to_have_attribute("data-polling", "no")
    expect(page.locator(".jb-strip .badge")).to_have_text("done")
    # Chrome logs the two refusals this test provoked on purpose (429 and 400); nothing else may appear
    expected = ("status of 429", "status of 400")
    _assert_local(requests, [e for e in errors if not any(x in e for x in expected)])
    assert sum(any(x in e for x in expected) for e in errors) == 2

    # the log is private on disk
    log = dash.home / "logs" / "jobs" / f"{first}.log"
    assert oct(log.stat().st_mode & 0o777) == "0o600"


def test_cross_origin_post_is_refused_and_nothing_is_queued(page: Page, dash):
    page.goto(dash.url + "/jobs")
    for headers in ({"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"}):
        res = page.request.post(dash.url + "/jobs", form={"kind": "scan"}, headers=headers)
        assert res.status == 403
        assert page.request.post(dash.url + "/jobs/1/cancel", headers=headers).status == 403
    assert page.request.get(dash.url + "/jobs/999999").status == 404


@pytest.mark.parametrize("width", [1280, 1920])
def test_jobs_page_has_no_horizontal_scroll(page: Page, dash, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(dash.url + "/jobs")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
