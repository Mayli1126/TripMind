"""对话绑定行程版本，回答不会直接修改已保存的行程。"""
from typing import Any

from pydantic import BaseModel, Field
from .planner_chat import PlannerChatMessage


class AssistantRequest(BaseModel):
    conversation_id: str | None = Field(default=None, max_length=100)
    base_version: int = Field(ge=1)
    messages: list[PlannerChatMessage] = Field(min_length=1, max_length=16)


class AssistantEvidence(BaseModel):
    path: str
    value: str


class AssistantToolEvidence(BaseModel):
    """本轮实际执行过的只读工具调用，用于让回答中的外部事实可追溯。"""

    tool: str = Field(max_length=80)
    arguments: dict[str, Any] = Field(default_factory=dict)
    ok: bool = True
    result: str = Field(default="", max_length=2000)


class AssistantResponse(BaseModel):
    conversation_summary: dict | None = None
    answer: str = Field(min_length=1, max_length=6000)
    evidence: list[AssistantEvidence] = Field(default_factory=list)
    tool_evidence: list[AssistantToolEvidence] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
    proposed_instruction: str | None = None
    can_apply: bool = False
    base_version: int


class AssistantRevisionRequest(BaseModel):
    base_version: int = Field(ge=1)
    instruction: str = Field(min_length=2, max_length=1000)
