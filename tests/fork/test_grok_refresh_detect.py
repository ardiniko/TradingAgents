"""T2.11: a grok token refresh inside the isolated home is detected and surfaced, never copied."""

import logging
import os
from pathlib import Path

import pytest

from tradingagents.fork import doctor, health, store
from tradingagents.fork.providers import grok_build
from tradingagents.fork.sentiment import x_grok

TOKEN = "FAKE-REFRESHED-TOKEN-xyz123"


@pytest.fixture
def real_grok(tmp_path, monkeypatch):
    home = tmp_path / "real_grok"
    home.mkdir()
    (home / "auth.json").write_text("OLD-SECRET")
    monkeypatch.setenv("GROK_HOME", str(home))
    return home


def marker() -> Path:
    return grok_build.refresh_marker()


def replace_link(grok_home: str) -> None:
    link = Path(grok_home) / "auth.json"
    link.unlink()
    link.write_text(TOKEN)


@pytest.mark.unit
def test_replaced_symlink_writes_marker_without_credentials(real_grok, caplog):
    caplog.set_level(logging.DEBUG)
    with grok_build.isolated_env(os.environ) as env:
        tmp_home = Path(env["HOME"])
        replace_link(env["GROK_HOME"])
    assert not tmp_home.exists()
    text = marker().read_text()
    assert text.splitlines()[1] == "refresh_in_isolation" and len(text.splitlines()) == 2
    assert TOKEN not in text and "OLD-SECRET" not in text
    assert grok_build.REFRESH_CATEGORY in caplog.text and TOKEN not in caplog.text


@pytest.mark.unit
def test_refresh_is_restored_by_atomic_rename_keeping_mode(real_grok, caplog):
    caplog.set_level(logging.DEBUG)
    auth = real_grok / "auth.json"
    os.chmod(auth, 0o600)
    old_inode = auth.stat().st_ino
    with grok_build.isolated_env(os.environ) as env:
        tmp_home = Path(env["HOME"])
        assert str(tmp_home).startswith(str(grok_build.refresh_marker().parent.parent / "tmp"))
        replace_link(env["GROK_HOME"])
        os.chmod(Path(env["GROK_HOME"]) / "auth.json", 0o644)
    assert not tmp_home.exists() and not auth.is_symlink()
    assert auth.stat().st_ino != old_inode and (auth.stat().st_mode & 0o777) == 0o600
    assert marker().exists() and "restored=True" in caplog.text
    assert TOKEN not in caplog.text and TOKEN not in marker().read_text()


@pytest.mark.unit
def test_refresh_during_a_timed_out_run_is_restored(real_grok, tmp_path):
    script = fake_grok(tmp_path, REPLACE + "sleep 5\n")
    model = grok_build.ChatGrokBuild(grok_bin=script, timeout=1)
    with pytest.raises(grok_build.ProviderError) as err:
        model._run("hi")
    assert err.value.category == "timeout"
    assert marker().exists()
    assert not (real_grok / "auth.json").is_symlink()


@pytest.mark.unit
def test_failed_replace_falls_back_to_warning_only(real_grok, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    def cross_device(*_a, **_k):
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(os, "replace", cross_device)
    with grok_build.isolated_env(os.environ) as env:
        tmp_home = Path(env["HOME"])
        replace_link(env["GROK_HOME"])
    assert not tmp_home.exists()
    assert (real_grok / "auth.json").read_text() == "OLD-SECRET"
    assert marker().exists() and "restored=False" in caplog.text and TOKEN not in caplog.text


@pytest.mark.unit
def test_extra_auth_file_counts_and_untouched_run_writes_nothing(real_grok):
    with grok_build.isolated_env(os.environ):
        pass
    assert not marker().exists()
    with grok_build.isolated_env(os.environ) as env:
        (Path(env["GROK_HOME"]) / "auth.new.json").write_text(TOKEN)
    assert marker().exists() and TOKEN not in marker().read_text()


@pytest.mark.unit
def test_marker_written_even_when_the_run_raises(real_grok):
    with pytest.raises(RuntimeError), grok_build.isolated_env(os.environ) as env:
        replace_link(env["GROK_HOME"])
        raise RuntimeError("boom")
    assert marker().exists()


def fake_grok(tmp_path, body):
    script = tmp_path / "fakegrok"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    return str(script)


REPLACE = 'rm "$GROK_HOME/auth.json"; echo ' + TOKEN + ' > "$GROK_HOME/auth.json"\n'


@pytest.mark.unit
def test_chat_model_run_detects_refresh(real_grok, tmp_path):
    model = grok_build.ChatGrokBuild(grok_bin=fake_grok(tmp_path, REPLACE + "echo '{\"text\": \"ok\"}'\n"))
    model._run("hi")
    assert marker().exists() and TOKEN not in marker().read_text()


@pytest.mark.unit
def test_x_fetch_run_detects_refresh(real_grok, tmp_path):
    x_grok.run_cli(fake_grok(tmp_path, REPLACE), "p")
    assert marker().exists() and TOKEN not in marker().read_text()


def stamp(path: Path, when: float) -> None:
    os.utime(path, (when, when))


def logged_in_status():
    return doctor.Status(cli_path="/usr/bin/grok", version="1.0.70", logged_in=True)


@pytest.mark.unit
def test_doctor_warns_and_keeps_marker_until_a_newer_login(real_grok):
    with grok_build.isolated_env(os.environ) as env:
        replace_link(env["GROK_HOME"])
    auth = real_grok / "auth.json"
    since = marker().read_text().splitlines()[0]
    stamp(auth, 1)  # old login
    warns = doctor.reauth_warnings(logged_in_status(), auth)
    assert warns == [{"category": "grok_reauth_recommended", "since": since, "action": "run `grok login`"}]
    assert marker().exists()
    # newer mtime but NOT logged in: kept
    stamp(auth, 4_000_000_000)
    assert doctor.reauth_warnings(doctor.Status(logged_in=False), auth)
    assert marker().exists()
    # newer mtime + logged in: cleared
    assert doctor.reauth_warnings(logged_in_status(), auth) == []
    assert not marker().exists()


@pytest.mark.unit
def test_no_marker_no_warning(real_grok):
    assert doctor.reauth_warnings(logged_in_status(), real_grok / "auth.json") == []


@pytest.mark.unit
def test_render_and_health_snapshot_carry_the_warning(real_grok):
    with grok_build.isolated_env(os.environ) as env:
        replace_link(env["GROK_HOME"])
    stamp(real_grok / "auth.json", 1)
    report = {
        "ok": True,
        "subscriptions": {"grok": {"logged_in": True, "version": "1.0.70", "error_category": None}},
        "warnings": doctor.reauth_warnings(logged_in_status(), real_grok / "auth.json"),
    }
    assert "grok_reauth_recommended" in doctor.render(
        {"subscriptions": {}, "ok": True, "warnings": report["warnings"]}
    )
    conn = store.connect(":memory:")
    snap = health.snapshot(conn, collector=lambda live=False: report)
    assert snap.warnings == [{"category": "grok_reauth_recommended",
                              "since": report["warnings"][0]["since"], "action": "run `grok login`"}]
    assert TOKEN not in repr(snap)
