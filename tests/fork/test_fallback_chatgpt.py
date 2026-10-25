"""T1.10: the ChatGPT plan client's native errors trigger the fallback chain."""

import json

import httpx
import openai
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, Field

from tradingagents.fork import fallback, usage
from tradingagents.fork.errors import ProviderAuthError, ProviderRateLimited
from tradingagents.llm_clients.chatgpt_auth import ChatGPTAuthError, ChatGPTUnreachable

pytestmark = pytest.mark.unit

RAW = "acct-secret-RAW-PROVIDER-TEXT"


def _response(status: int) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("POST", "https://example.invalid/v1"),
                          json={"error": {"message": RAW}})


def _native(kind: str) -> Exception:
    r = _response({"rate": 429, "auth": 401, "denied": 403, "server": 500}.get(kind, 400))
    if kind == "rate":
        return openai.RateLimitError(RAW, response=r, body=None)
    if kind == "auth":
        return openai.AuthenticationError(RAW, response=r, body=None)
    if kind == "denied":
        return openai.PermissionDeniedError(RAW, response=r, body=None)
    if kind == "bad":
        return openai.BadRequestError(RAW, response=r, body=None)
    if kind == "server":
        return openai.InternalServerError(RAW, response=r, body=None)
    if kind == "chatgpt_auth":
        return ChatGPTAuthError(RAW)
    if kind == "chatgpt_unreachable":
        return ChatGPTUnreachable(RAW)
    raise KeyError(kind)


class Schema(BaseModel):
    answer: str = "x"


class Fake(BaseChatModel):
    tag: str = "ok"
    exc: object = None
    log: list = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _boom(self):
        self.log.append("call")
        if self.exc is not None:
            raise self.exc

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._boom()
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.tag))])

    def with_structured_output(self, schema, **kwargs):
        return RunnableLambda(lambda _: self._boom() or schema(answer=self.tag))


def role_chain(primary: Fake, fallback_model: Fake):
    recorder = usage.UsageRecorder()
    slots = [fallback.Slot("chatgpt", "gpt-6.1-sol", False, lambda: primary),
             fallback.Slot("claude_code", "opus", False, lambda: fallback_model)]
    return fallback.RoleLLM("research_manager", slots, recorder), recorder


def walk(exc):
    seen = []
    while exc is not None:
        seen.append(exc)
        yield exc
        exc = exc.__cause__ or exc.__context__


@pytest.mark.parametrize("kind", ["rate", "auth", "denied", "chatgpt_auth", "chatgpt_unreachable"])
def test_chatgpt_errors_fall_back_and_record_the_origin(kind):
    claude = Fake(tag="claude")
    llm, recorder = role_chain(Fake(exc=_native(kind)), claude)

    assert llm.invoke("hi").content == "claude"

    entry = recorder.snapshot()["roles"]["research_manager"]
    assert entry["provider"] == "claude_code" and entry["fallback_from"] == "chatgpt"


def test_structured_output_path_also_converts():
    llm, recorder = role_chain(Fake(exc=_native("rate")), Fake(tag="c"))

    assert llm.with_structured_output(Schema).invoke("p") == Schema(answer="c")
    assert recorder.snapshot()["roles"]["research_manager"]["fallback_from"] == "chatgpt"


@pytest.mark.parametrize("kind,typed", [("rate", ProviderRateLimited), ("auth", ProviderAuthError),
                                        ("denied", ProviderAuthError), ("chatgpt_unreachable", ProviderAuthError)])
def test_when_every_provider_fails_the_typed_error_carries_no_raw_text(kind, typed):
    llm, _ = role_chain(Fake(exc=_native(kind)), Fake(exc=_native(kind)))

    with pytest.raises(typed) as err:
        llm.invoke("hi")

    assert err.value.__cause__ is None and err.value.__context__ is None
    assert all(RAW not in str(e) and RAW not in repr(e) for e in walk(err.value))


def test_the_log_names_only_the_category(caplog):
    llm, _ = role_chain(Fake(exc=_native("rate")), Fake())
    with caplog.at_level("INFO", logger="tradingagents.fork.fallback"):
        llm.invoke("hi")

    assert "rate_limited" in caplog.text and RAW not in caplog.text


@pytest.mark.parametrize("kind", ["bad", "server"])
def test_other_openai_errors_propagate_unchanged(kind):
    native = _native(kind)
    second = Fake()
    llm, _ = role_chain(Fake(exc=native), second)

    with pytest.raises(type(native)) as err:
        llm.invoke("hi")

    assert err.value is native and second.log == []


def test_fallback_usage_reaches_fork_usage_json(tmp_path):
    llm, recorder = role_chain(Fake(exc=_native("rate")), Fake(tag="c"))
    llm.invoke("hi")
    path = tmp_path / "fork_usage.json"
    path.write_text(json.dumps(recorder.snapshot()))

    roles = json.loads(path.read_text())["roles"]
    assert roles["research_manager"]["fallback_from"] == "chatgpt"
