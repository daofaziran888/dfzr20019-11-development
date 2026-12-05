"""投递委派与交接队列的请求/响应契约。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _StrictModel(BaseModel):
    """与既有契约一致：拒绝未知字段、自动去空白。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Delivery(_StrictModel):
    """入队一笔目标投递。

    target 为目标平台标识（如 P8）；缺省表示遗留的无目标单队列投递，
    该类投递不参与目标许可校验。
    """

    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    target: str | None = Field(default=None, min_length=1, max_length=100)


class Lease(_StrictModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


class Receipt(_StrictModel):
    token: str = Field(min_length=1, max_length=100)


class Delegation(_StrictModel):
    """管理员按目标给节点委派发送许可，并指定有效期。"""

    target: str = Field(min_length=1, max_length=100, pattern=r"\S")
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")
    ttl_seconds: int | None = Field(default=None, gt=0, le=10 * 365 * 24 * 3600)
    expires_at: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _require_validity_window(self) -> "Delegation":
        if self.ttl_seconds is None and self.expires_at is None:
            raise ValueError("必须提供 ttl_seconds 或 expires_at 以限定委托有效期")
        return self


class RevokePayload(_StrictModel):
    reason: str | None = Field(default=None, max_length=500)


class HandbackNote(BaseModel):
    """一笔可核对的交回结果。"""

    id: int
    delivery_id: int
    reference: str
    target: str | None
    worker: str
    reason: str
    at: float
    delegation_id: int | None = None


class RevokeResult(BaseModel):
    """收回委托的核对结果：未出站的被交回，已出站的列出但仍可确认回执。"""

    delegation: dict[str, Any]
    handed_back: list[dict[str, Any]]
    already_outbound: list[dict[str, Any]]
