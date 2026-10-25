"""T1.6: per-role usage accounting."""

import json

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda

from tradingagents.fork import fallback, usage

pytestmark = pytest.mark.unit


def test_recorder_aggregates_per_role_and_provider():
    rec = usage.UsageRecorder()
    rec.record("trader", "claude_code", "opus", ok=False, wall_ms=50)
    rec.record("trader", "chatgpt", "gpt", ok=True, wall_ms=100, input_tokens=10, output_tokens=4,
               fallback_from="claude_code")
    rec.record("trader", "chatgpt", "gpt", ok=True, wall_ms=20, input_tokens=5, output_tokens=1)

    snap = rec.snapshot(ticker="AAPL")

    trader = snap["roles"]["trader"]
    assert (trader["calls"], trader["failures"], trader["input_tokens"], trader["output_tokens"],
            trader["wall_ms"]) == (2, 1, 15, 5, 170)
    assert (trader["provider"], trader["model"], trader["fallback_from"]) == ("chatgpt", "gpt", "claude_code")
    assert trader["by_provider"]["claude_code"]["failures"] == 1
    assert snap["totals"]["calls"] == 2 and snap["ticker"] == "AAPL"


def test_cli_usage_counts_cached_input_tokens():
    call = usage.CallUsage()
    call.add_cli_usage({"input_tokens": 100, "output_tokens": 30, "cache_read_input_tokens": 20,
                        "cache_creation_input_tokens": 5, "reasoning_tokens": 9})
    assert call.tokens == (125, 30)


def test_cli_usage_wins_over_callback_usage_so_nothing_counts_twice():
    call = usage.CallUsage()
    call.cb_in, call.cb_out = 1, 1
    call.add_cli_usage({"input_tokens": 10, "output_tokens": 2})
    assert call.tokens == (10, 2)


class Run:
    """Stands in for a CLI chat model: ``_run`` returns a reply dict with usage."""

    def _run(self, *a):
        return {"usage": {"input_tokens": 9, "output_tokens": 4}, "result": "r"}


def test_tap_reports_a_cli_reply_to_the_current_call_and_is_idempotent():
    llm = Run()
    usage.tap_cli_usage(usage.tap_cli_usage(llm))
    call = usage.CallUsage()
    token = usage.activate(call)
    try:
        llm._run()
    finally:
        usage.deactivate(token)
    llm._run()   # outside a call: ignored

    assert call.tokens == (9, 4)


class Chat(BaseChatModel):
    @property
    def _llm_type(self):
        return "chat"

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        message = AIMessage(content="hi", usage_metadata={"input_tokens": 11, "output_tokens": 6, "total_tokens": 17})
        return ChatResult(generations=[ChatGeneration(message=message)])


def _facade(llm, structured=None):
    rec = usage.UsageRecorder()
    return fallback.RoleLLM("trader", [fallback.Slot("chatgpt", "gpt", True, lambda: llm)], rec), rec


def test_chat_model_usage_metadata_is_recorded_for_text_calls():
    llm, rec = _facade(Chat())
    llm.invoke("hi")
    trader = rec.snapshot()["roles"]["trader"]
    assert (trader["calls"], trader["input_tokens"], trader["output_tokens"]) == (1, 11, 6)
    assert trader["wall_ms"] >= 0


def test_structured_output_calls_are_counted_with_tokens_from_the_model_run_inside():
    class Structured(Chat):
        def with_structured_output(self, schema, **kw):
            return RunnableLambda(lambda x, config=None: self.invoke(x, config) and {"k": 1})

    llm, rec = _facade(Structured())
    assert llm.with_structured_output(dict).invoke("hi") == {"k": 1}
    trader = rec.snapshot()["roles"]["trader"]
    assert (trader["calls"], trader["input_tokens"], trader["output_tokens"]) == (1, 11, 6)


def test_structured_output_of_a_cli_model_counts_tokens_through_the_run_tap():
    class CliModel(Run):
        def with_structured_output(self, schema, **kw):
            return RunnableLambda(lambda x: self._run() and {"k": 1})

    llm, rec = _facade(CliModel())
    llm.with_structured_output(dict).invoke("hi")
    assert rec.snapshot()["roles"]["trader"]["input_tokens"] == 9


def test_write_run_usage_writes_json_under_ticker_and_date(tmp_path):
    cache = {}
    rec = usage.recorder_for(cache)
    rec.record("trader", "chatgpt", "gpt", ok=True, wall_ms=5, input_tokens=2, output_tokens=1)

    path = usage.write_run_usage(cache, tmp_path, "AAPL", "2026-10-01")

    assert path == tmp_path / "AAPL" / "2026-10-01" / "fork_usage.json"
    data = json.loads(path.read_text())
    assert data["roles"]["trader"]["provider"] == "chatgpt" and data["ticker"] == "AAPL"


def test_nothing_is_written_when_the_fork_recorded_nothing(tmp_path):
    assert usage.write_run_usage({}, tmp_path, "AAPL", "2026-10-01") is None
    assert usage.write_run_usage({usage.USAGE_KEY: usage.UsageRecorder()}, tmp_path, "AAPL", "2026-10-01") is None
    assert not list(tmp_path.iterdir())


def test_reset_clears_the_previous_run():
    cache = {}
    usage.recorder_for(cache).record("trader", "chatgpt", "g", ok=True, wall_ms=1)
    usage.reset_run_usage(cache)
    assert usage.recorder_for(cache).snapshot()["roles"] == {}


def test_a_ticker_that_escapes_the_results_dir_writes_nothing(tmp_path):
    cache = {}
    usage.recorder_for(cache).record("trader", "chatgpt", "g", ok=True, wall_ms=1)
    assert usage.write_run_usage(cache, tmp_path / "r", "../..", "2026-10-01") is None
