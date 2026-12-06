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
    summary="回报移车结果：success 经现场校验确认后才更新车位；failure 保持原位；重报幂等",
)
def report_ticket(ticket_id: str, payload: ReportRequest, db: Session = Depends(get_db)) -> dict:
    return services.report_ticket(db, ticket_id, payload)
