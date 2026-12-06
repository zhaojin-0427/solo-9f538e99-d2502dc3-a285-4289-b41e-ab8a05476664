"""API 请求 / 响应模型（OpenAPI 契约）。"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# 填单
# ---------------------------------------------------------------------------

class TrackInput(BaseModel):
    name: str = Field(..., min_length=1, max_length=16, description="股道名称，如 T1；三条股道名称不可重复")
    capacity: int = Field(..., ge=0, le=12, description="该股道最多能停几节车（0 表示不可停车）")

    model_config = {"json_schema_extra": {"examples": [{"name": "T1", "capacity": 3}]}}


class SessionCreate(BaseModel):
    title: str = Field("调车演练", max_length=128, description="演练名称")
    tracks: list[TrackInput] = Field(
        ..., min_length=3, max_length=3,
        description="三条单端股道及其容量（顺序即 T1/T2/T3 编号顺序）",
    )
    inbound: list[str] = Field(
        ..., min_length=1, max_length=7,
        description="从道口往里排的车号，至多 7 节；第 1 个就是紧挨道口、每步最先牵出的车",
        examples=[["C01", "C02", "C03", "C04", "C05", "C06", "C07"]],
    )
    unload_order: list[str] = Field(
        ..., min_length=1, max_length=7,
        description="卸车顺序（车号序列）；必须是 inbound 全部车号的一个排列，交车严格按此单",
        examples=[["C07", "C05", "C03", "C01", "C06", "C04", "C02"]],
    )
    seal_track: str = Field(..., description="待封（交检修）股道名称，必须与 tracks 中某条一致")

    model_config = {
        "json_schema_extra": {
            "example": {
                "title": "七车三股道腾道演练",
                "tracks": [
                    {"name": "T1", "capacity": 3},
                    {"name": "T2", "capacity": 2},
                    {"name": "T3", "capacity": 2},
                ],
                "inbound": ["C01", "C02", "C03", "C04", "C05", "C06", "C07"],
                "unload_order": ["C07", "C05", "C03", "C01", "C06", "C04", "C02"],
                "seal_track": "T3",
            }
        }
    }


class ReportRequest(BaseModel):
    result: Literal["success", "failure"] = Field(
        ..., description="success=确认移成（系统校验通过后才更新车位）；failure=未移成（车位不变，可从原位重领续排）"
    )
    report_id: Optional[str] = Field(
        None, max_length=64,
        description=(
            "客户端回报号（全局唯一幂等号）。同一回报号重发**本单原结果**标 duplicate=true，"
            "返回原流水与那次办理后的车位；同一回报号填到**别的单**返回 409 REPORT_ID_CONFLICT。"
        ),
    )
    note: Optional[str] = Field(None, max_length=500, description="回报备注（如失败原因）")


class ReplanRequest(BaseModel):
    title: Optional[str] = Field(None, max_length=128)


# ---------------------------------------------------------------------------
# 响应
# ---------------------------------------------------------------------------

class TicketView(BaseModel):
    id: str
    seq: int
    phase: Literal["before", "after"]
    status: str
    attempts: int
    step: dict[str, Any]
    created_at: Optional[str] = None
    claimed_at: Optional[str] = None
    succeeded_at: Optional[str] = None


class ReportView(BaseModel):
    id: str
    ticket_id: str
    report_id: Optional[str]
    result: str
    applied: bool
    duplicate: bool = False
    note: Optional[str] = None
    created_at: Optional[str] = None
    yard_after: Optional[dict[str, Any]] = None
    ticket: TicketView


class ClaimView(BaseModel):
    ticket: TicketView
    active_ticket: bool = False
    message: str


class YardView(BaseModel):
    lead: list[str]
    tracks: dict[str, list[str]]
    delivered: list[str]
    sealed: bool


class PlanView(BaseModel):
    solvable: bool
    reason: Optional[str] = None
    seal_track: Optional[str] = None
    seal_after_seq: Optional[int] = None
    seal_marker_after_step: int = 0
    pulls_before_maintenance: int = 0
    pulls_after_seal: int = 0
    pulls_total: int = 0
    three_track_feasible: bool = False
    two_track_direct_feasible: bool = False
    checkpoint_state: Optional[dict[str, Any]] = None
    steps: list[dict[str, Any]] = []
    trace: list[dict[str, Any]] = []
    revision_id: Optional[str] = None
    revision_no: Optional[int] = None


class SessionView(BaseModel):
    id: str
    title: str
    phase: str
    seal_track: str
    config: SessionCreate
    yard: YardView
    plan: PlanView
    tickets: list[TicketView] = []
    confirmed_pulls_before: int = 0
    confirmed_pulls_total: int = 0
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class SessionSummary(BaseModel):
    id: str
    title: str
    phase: str
    seal_track: str
    pulls_before_maintenance: int
    pulls_total: int
    confirmed_pulls_before: int
    created_at: Optional[str] = None


class HandoverResult(BaseModel):
    session: SessionView
    handover: dict[str, Any]
    post_seal_plan: dict[str, Any]


class EventView(BaseModel):
    id: str
    action: str
    detail: dict[str, Any]
    created_at: Optional[str] = None


class ErrorBody(BaseModel):
    code: str
    message: str
    detail: Optional[Any] = None
