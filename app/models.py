"""SQLite 现场与单据模型。

* ``sessions``       一次调车演练（一份填单配置 + 当前阶段 + 计数）
* ``plan_revisions`` 每次排产/重排生成的方案（含完整走法 JSON）
* ``yard_state``     现场车位唯一事实源（道口车列 / 三股道栈 / 已交车 / 封道标记）
* ``tickets``        作业单：方案中的每一步一张单（领单、回报、确认状态）
* ``reports``        回报流水（带客户端幂等号，重报不重记）
* ``audit_events``   审计事件（建场、领单、回报、封道、重排等）
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def _uuid() -> str:
    return uuid.uuid4().hex[:16]


def _now() -> datetime:
    # SQLite 存 naive UTC，序列化时再标注 Z
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SessionRow(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String(128), default="调车演练")
    # 原始填单：{tracks:[{name,capacity}], inbound:[...], unload_order:[...], seal_track}
    config_json: Mapped[str] = mapped_column(Text, nullable=False)
    # planned（已排方案待执行）/ running（已有确认移车）/ sealed（已交检修，终态）/
    # unsolvable（无解停发）
    phase: Mapped[str] = mapped_column(String(16), default="planned", index=True)
    seal_track: Mapped[str] = mapped_column(String(32))
    active_revision_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 最新方案摘要计数 {pulls_before, pulls_after, pulls_total, solvable, reason}
    summary_json: Mapped[str] = mapped_column(Text, default="{}")
    confirmed_pulls_before: Mapped[int] = mapped_column(Integer, default=0)
    confirmed_pulls_total: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)

    revisions: Mapped[list["PlanRevision"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", order_by="PlanRevision.revision_no"
    )
    yard: Mapped["YardStateRow | None"] = relationship(
        back_populates="session", cascade="all, delete-orphan", uselist=False
    )
    tickets: Mapped[list["Ticket"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", order_by="Ticket.seq"
    )
    events: Mapped[list["AuditEvent"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", order_by="AuditEvent.created_at"
    )


class PlanRevision(Base):
    __tablename__ = "plan_revisions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"), index=True)
    revision_no: Mapped[int] = mapped_column(Integer, default=1)
    source: Mapped[str] = mapped_column(String(16), default="create")  # create | replan
    plan_json: Mapped[str] = mapped_column(Text, nullable=False)  # Plan.to_dict()
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    session: Mapped[SessionRow] = relationship(back_populates="revisions")


class YardStateRow(Base):
    __tablename__ = "yard_state"

    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    lead_json: Mapped[str] = mapped_column(Text, default="[]")
    tracks_json: Mapped[str] = mapped_column(Text, default="{}")  # {股道名: [道口端->里端]}
    delivered_json: Mapped[str] = mapped_column(Text, default="[]")
    sealed: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)

    session: Mapped[SessionRow] = relationship(back_populates="yard")


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (UniqueConstraint("revision_id", "seq", name="uq_ticket_revision_seq"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"), index=True)
    revision_id: Mapped[str] = mapped_column(ForeignKey("plan_revisions.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    phase: Mapped[str] = mapped_column(String(16))  # before | after
    step_json: Mapped[str] = mapped_column(Text, nullable=False)  # 方案步骤 dict
    # pending 可领 | claimed 已领未报 | succeeded 移成已确认 | failed 移未成可重领 | superseded 被重排作废
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    succeeded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)

    session: Mapped[SessionRow] = relationship(back_populates="tickets")
    reports: Mapped[list["Report"]] = relationship(
        back_populates="ticket", cascade="all, delete-orphan", order_by="Report.created_at"
    )


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    ticket_id: Mapped[str] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    report_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True, index=True)
    result: Mapped[str] = mapped_column(String(16))  # success | failure
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    applied: Mapped[bool] = mapped_column(Boolean, default=False)  # 该回报是否实际更新了车位
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    ticket: Mapped[Ticket] = relationship(back_populates="reports")


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"), index=True)
    action: Mapped[str] = mapped_column(String(32), index=True)
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    session: Mapped[SessionRow] = relationship(back_populates="events")
