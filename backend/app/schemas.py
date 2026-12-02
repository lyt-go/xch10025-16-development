"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    # 允许终端/脚本把 file_no、application_no、group_code 等协作上下文
    # 直接放在动作请求体顶层；路由层会把它们并入 context 交给领域服务。
    model_config = ConfigDict(extra="allow")

    action: str
    remark: str | None = None
    # 领域动作的附加上下文（如路线范围协作中的 file_no/application_no/group_code）
    context: dict[str, Any] | None = None
