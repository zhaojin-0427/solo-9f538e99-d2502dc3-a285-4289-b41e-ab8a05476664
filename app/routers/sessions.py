"""演练会话相关路由：建场排产、查询、领单、重排、交检修、事件流。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from .. import services
from ..db import get_db
from ..schemas import (
    ClaimView,
    EventView,
    HandoverResult,
    SessionCreate,
    SessionSummary,
    SessionView,
)

router = APIRouter(prefix="/api", tags=["调车演练会话"])


@router.get("/health", tags=["系统"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "yard-shunting-drill"}


@router.post(
    "/demo/seed",
    response_model=SessionView,
    summary="载入内置示例场景并完成排产",
)
def demo_seed(db: Session = Depends(get_db)) -> dict:
    row = services.seed_demo(db)
    return services.serialize_session(db, row)


@router.post(
    "/sessions",
    response_model=SessionView,
    status_code=201,
    summary="填单建场并排出走法（无解时返回 phase=unsolvable，不发单）",
)
def create_session(payload: SessionCreate, db: Session = Depends(get_db)) -> dict:
    row = services.create_session(db, payload)
    return services.serialize_session(db, row)


@router.get(
    "/sessions",
    response_model=list[SessionSummary],
    summary="列出全部演练会话（SQLite 持久化）",
)
def list_sessions(db: Session = Depends(get_db)) -> list[dict]:
    return [services.session_summary(r) for r in services.list_sessions(db)]


@router.get(
    "/sessions/{session_id}",
    response_model=SessionView,
    summary="查询会话：现场车位、方案与全部单据状态",
)
def get_session(session_id: str, db: Session = Depends(get_db)) -> dict:
    row = services.get_session(db, session_id)
    return services.serialize_session(db, row)


@router.delete(
    "/sessions/{session_id}",
    summary="删除会话及其现场、单据、流水（自测/清理用）",
)
def delete_session(session_id: str, db: Session = Depends(get_db)) -> dict[str, bool]:
    services.delete_session(db, session_id)
    return {"ok": True}


@router.post(
    "/sessions/{session_id}/replan",
    response_model=SessionView,
    summary="按当前已确认车位重新排产（未移成后从原位续排）",
)
def replan(session_id: str, db: Session = Depends(get_db)) -> dict:
    return services.replan(db, session_id)


@router.post(
    "/sessions/{session_id}/tickets/claim",
    response_model=ClaimView,
    summary="领一单：每次只领交检修前的下一张待办单",
)
def claim_ticket(session_id: str, db: Session = Depends(get_db)) -> dict:
    return services.claim_next(db, session_id)


@router.post(
    "/sessions/{session_id}/handover",
    response_model=HandoverResult,
    summary="交检修/封道：三道闸门全过才受理，此后禁止取放",
)
def handover(session_id: str, db: Session = Depends(get_db)) -> dict:
    return services.handover(db, session_id)


@router.get(
    "/sessions/{session_id}/events",
    response_model=list[EventView],
    summary="审计事件流（领单、回报、确认、封道、重排）",
)
def list_events(session_id: str, db: Session = Depends(get_db)) -> list[dict]:
    return services.list_events(db, session_id)
