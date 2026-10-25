"""Pydantic shapes for the X sentiment fetch (T2.1).

``XSentiment`` is the one object callers see: ``status`` says whether data is present
(``ok``), deliberately absent because the run is historical (``withheld``), or could not
be had (``unavailable``, with a fixed ``reason`` category and never CLI text).
``ModelOutput`` is what the model must return as its final JSON.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

POST_TEXT_MAX = 280
VolumeTrend = Literal["rising", "flat", "falling", "unknown"]
Warning = Literal["pump", "bot", "coordinated"]


class NotablePost(BaseModel):
    url: str
    author: str
    ts: str
    text: str

    @field_validator("url")
    @classmethod
    def _http_only(cls, value: str) -> str:
        if not value.startswith(("https://", "http://")):
            raise ValueError("url must be http(s)")
        return value

    @field_validator("text")
    @classmethod
    def _cap(cls, value: str) -> str:
        return value[:POST_TEXT_MAX]


class ModelOutput(BaseModel):
    """The JSON the model returns. Unknown keys are ignored."""

    model_config = ConfigDict(extra="ignore")

    score: float = Field(ge=-1.0, le=1.0)
    post_volume_trend: VolumeTrend
    themes: list[str] = Field(default_factory=list, max_length=20)
    notable_posts: list[NotablePost] = Field(default_factory=list, max_length=20)
    warnings: list[Warning] = Field(default_factory=list)


class XSentiment(BaseModel):
    status: Literal["ok", "withheld", "unavailable"]
    reason: str | None = None
    fetched_at: str
    source: Literal["grok_x"] = "grok_x"
    cashtag: str
    score: float | None = Field(default=None, ge=-1.0, le=1.0)
    post_volume_trend: VolumeTrend | None = None
    themes: list[str] = Field(default_factory=list)
    notable_posts: list[NotablePost] = Field(default_factory=list)
    warnings: list[Warning] = Field(default_factory=list)
    usage: dict[str, int] = Field(default_factory=dict)
    x_tools: list[str] = Field(default_factory=list)
