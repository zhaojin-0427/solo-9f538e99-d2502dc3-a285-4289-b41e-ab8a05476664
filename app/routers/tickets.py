"""作业单回报路由。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from .. import services
from ..db import get_db
from ..schemas import ReportRequest, ReportView

router = APIRouter(prefix="/api/tickets", tags=["作业单回报"])


@router.post(
    "/{ticket_id}/report",
    response_model=ReportView,
    summary="回报移车结果：先入账的有效回报为准；成败相撞串行裁决；回报号重发幂等、串号冲突",
    description=(
        "语义与冲突约定：\n"
        "- `success` 经当前车位校验通过后，才在同一事务更新车位/单据/牵数/流水；"
        "`failure` 不触碰现场，单据置 `failed`，重新领单（attempts+1）后可报新结果。\n"
        "- 同一张单的并发回报按会话串行闸裁决：**先提交入账的有效回报为准**；"
        "后到的相反结果返回 `409 TICKET_REPORT_CONFLICT`，且不写车位/单据/牵数/流水；"
        "若闸被长时间占用则返回 `409 REPORT_IN_PROGRESS`，可稍后重发。\n"
        "- 同一 `report_id` 重发**本单原结果**：`duplicate=true`，返回原流水与"
        "**那次办理后**的车位快照 `yard_after`（移车之后再重发也不会错位）。\n"
        "- 已被占用的 `report_id` 填到**别的单**：`409 REPORT_ID_CONFLICT`。\n"
        "- 单据已 `succeeded` 后的无号重复回报仍返回 `duplicate=true`，不重复计数。\n"
        "- 会话已交检修封道后回报：`409 SESSION_SEALED`。"
    ),
)
def report_ticket(ticket_id: str, payload: ReportRequest, db: Session = Depends(get_db)) -> dict:
    return services.report_ticket(db, ticket_id, payload)
