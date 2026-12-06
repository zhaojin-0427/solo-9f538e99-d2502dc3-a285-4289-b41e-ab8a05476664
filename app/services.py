"""业务服务层：填单校验、排产落库、领单/回报/封道的状态机。

所有车位变更只发生在 ``report_ticket`` 中“确认移成且校验通过”的同一个事务里；
失败回报与重复回报都不会改动现场。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import domain
from .errors import ApiError
from .models import (
    AuditEvent,
    PlanRevision,
    Report,
    SessionRow,
    Ticket,
    YardStateRow,
)
from .schemas import ReportRequest, SessionCreate

DEMO_CONFIG: dict[str, Any] = {
    "title": "示例·七车三股道腾 T3 交检修",
    "tracks": [
        {"name": "T1", "capacity": 3},
        {"name": "T2", "capacity": 2},
        {"name": "T3", "capacity": 2},
    ],
    "inbound": ["C01", "C02", "C03", "C04", "C05", "C06", "C07"],
    "unload_order": ["C07", "C05", "C03", "C01", "C06", "C04", "C02"],
    "seal_track": "T3",
}


# ---------------------------------------------------------------------------
# 配置校验与上下文
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    raw: dict[str, Any]
    title: str
    track_names: tuple[str, ...]
    capacities: tuple[int, ...]
    inbound: tuple[str, ...]
    order: tuple[str, ...]
    seal_name: str
    seal_index: int


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_config(payload: SessionCreate | dict[str, Any] | str) -> Config:
    if isinstance(payload, str):
        data = json.loads(payload)
    elif isinstance(payload, SessionCreate):
        data = payload.model_dump()
    else:
        data = dict(payload)

    tracks = data.get("tracks") or []
    if len(tracks) != domain.TRACK_COUNT:
        raise ApiError("BAD_TRACK_COUNT", "必须填写恰好三条单端股道。", 422)
    names = [str(t["name"]).strip() for t in tracks]
    if any(not n for n in names):
        raise ApiError("BAD_TRACK_NAME", "股道名称不能为空。", 422)
    if len(set(names)) != len(names):
        raise ApiError("DUP_TRACK_NAME", f"股道名称重复：{names}，三条股道必须同名唯一。", 422)
    caps = tuple(int(t["capacity"]) for t in tracks)
    if any(c < 0 for c in caps):
        raise ApiError("BAD_CAPACITY", "股道容量不能为负。", 422)

    inbound = [str(c).strip() for c in data.get("inbound", [])]
    if not (1 <= len(inbound) <= domain.MAX_CARS):
        raise ApiError("BAD_INBOUND_COUNT", f"从道口往里排的车号须为 1–{domain.MAX_CARS} 节。", 422)
    if any(not c for c in inbound):
        raise ApiError("BAD_CAR_ID", "车号不能为空。", 422)
    if len(set(inbound)) != len(inbound):
        raise ApiError("DUP_CAR_ID", f"车号重复：{inbound}；每节车只能出现一次。", 422)

    order = [str(c).strip() for c in data.get("unload_order", [])]
    if len(order) != len(inbound):
        raise ApiError(
            "BAD_ORDER_LENGTH",
            f"卸车顺序 {len(order)} 辆与现场车列 {len(inbound)} 辆不一致；"
            "卸车顺序须覆盖全部车号（每辆恰好一次）。",
            422,
        )
    if len(set(order)) != len(order) or set(order) != set(inbound):
        missing = [c for c in inbound if c not in order]
        extra = [c for c in order if c not in set(inbound)]
        raise ApiError(
            "BAD_ORDER_SET",
            f"卸车顺序必须是全部车号的排列。缺失/多余：{missing or extra}。",
            422,
        )

    seal_name = str(data.get("seal_track", "")).strip()
    if seal_name not in names:
        raise ApiError(
            "BAD_SEAL_TRACK",
            f"待封股道 {seal_name!r} 不在三条股道 {names} 中。",
            422,
        )
    seal_index = names.index(seal_name)
    return Config(
        raw=data,
        title=str(data.get("title") or "调车演练"),
        track_names=tuple(names),
        capacities=caps,
        inbound=tuple(inbound),
        order=tuple(order),
        seal_name=seal_name,
        seal_index=seal_index,
    )


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def ticket_view(t: Ticket) -> dict[str, Any]:
    return {
        "id": t.id,
        "seq": t.seq,
        "phase": t.phase,
        "status": t.status,
        "attempts": t.attempts,
        "step": json.loads(t.step_json),
        "created_at": _iso(t.created_at),
        "claimed_at": _iso(t.claimed_at),
        "succeeded_at": _iso(t.succeeded_at),
    }


def yard_view(row: YardStateRow, cfg: Config) -> dict[str, Any]:
    return {
        "lead": json.loads(row.lead_json),
        "tracks": {name: list(json.loads(row.tracks_json).get(name, [])) for name in cfg.track_names},
        "delivered": json.loads(row.delivered_json),
        "sealed": bool(row.sealed),
    }


def load_state(row: YardStateRow) -> domain.YardState:
    return state_from_row(row, parse_config(row.config_json))


def state_from_row(row: YardStateRow, cfg: Config) -> domain.YardState:
    tracks_dict = json.loads(row.tracks_json)
    tracks = tuple(tuple(tracks_dict.get(name, [])) for name in cfg.track_names)
    return domain.YardState(
        lead=tuple(json.loads(row.lead_json)),
        tracks=tracks,
        delivered=tuple(json.loads(row.delivered_json)),
    )


def persist_state(row: YardStateRow, state: domain.YardState, cfg: Config) -> None:
    row.lead_json = json.dumps(list(state.lead), ensure_ascii=False)
    row.tracks_json = json.dumps(
        {name: list(state.tracks[i]) for i, name in enumerate(cfg.track_names)},
        ensure_ascii=False,
    )
    row.delivered_json = json.dumps(list(state.delivered), ensure_ascii=False)


def active_revision(db: Session, row: SessionRow) -> Optional[PlanRevision]:
    if not row.active_revision_id:
        return None
    return db.get(PlanRevision, row.active_revision_id)


def serialize_session(db: Session, row: SessionRow) -> dict[str, Any]:
    cfg = parse_config(row.config_json)
    rev = active_revision(db, row)
    plan_dict: dict[str, Any]
    if rev is not None:
        plan_dict = json.loads(rev.plan_json)
        plan_dict["revision_id"] = rev.id
        plan_dict["revision_no"] = rev.revision_no
    else:
        plan_dict = {
            "solvable": False, "reason": "尚未排产", "steps": [], "trace": [],
            "pulls_before_maintenance": 0, "pulls_after_seal": 0, "pulls_total": 0,
        }

    tickets = (
        db.scalars(
            select(Ticket)
            .where(Ticket.revision_id == rev.id)
            .order_by(Ticket.seq)
        ).all()
        if rev is not None
        else []
    )
    yard_row = row.yard
    return {
        "id": row.id,
        "title": row.title,
        "phase": row.phase,
        "seal_track": row.seal_track,
        "config": cfg.raw,
        "yard": yard_view(yard_row, cfg) if yard_row else {"lead": [], "tracks": {n: [] for n in cfg.track_names}, "delivered": [], "sealed": False},
        "plan": plan_dict,
        "tickets": [ticket_view(t) for t in tickets],
        "confirmed_pulls_before": row.confirmed_pulls_before,
        "confirmed_pulls_total": row.confirmed_pulls_total,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def session_summary(row: SessionRow) -> dict[str, Any]:
    summary = json.loads(row.summary_json or "{}")
    return {
        "id": row.id,
        "title": row.title,
        "phase": row.phase,
        "seal_track": row.seal_track,
        "pulls_before_maintenance": summary.get("pulls_before", 0),
        "pulls_total": summary.get("pulls_total", 0),
        "confirmed_pulls_before": row.confirmed_pulls_before,
        "created_at": _iso(row.created_at),
    }


def add_event(db: Session, session_id: str, action: str, detail: dict[str, Any]) -> AuditEvent:
    ev = AuditEvent(session_id=session_id, action=action, detail_json=json.dumps(detail, ensure_ascii=False))
    db.add(ev)
    return ev


def get_session(db: Session, session_id: str) -> SessionRow:
    row = db.get(SessionRow, session_id)
    if row is None:
        raise ApiError("SESSION_NOT_FOUND", f"演练会话 {session_id} 不存在。", 404)
    return row


# ---------------------------------------------------------------------------
# 建场 + 排产
# ---------------------------------------------------------------------------

def _build_plan_and_tickets(db: Session, row: SessionRow, cfg: Config, source: str) -> PlanRevision:
    start = domain.initial_state(cfg.inbound)
    plan = domain.plan_two_phase(start, cfg.order, cfg.capacities, cfg.track_names, cfg.seal_index)
    plan_payload = plan.to_dict(cfg.track_names, cfg.order, cfg.seal_name)

    rev_no = db.scalar(
        select(PlanRevision.revision_no).where(PlanRevision.session_id == row.id).order_by(PlanRevision.revision_no.desc()).limit(1)
    ) or 0
    rev = PlanRevision(
        session_id=row.id,
        revision_no=rev_no + 1,
        source=source,
        plan_json=json.dumps(plan_payload, ensure_ascii=False),
    )
    db.add(rev)
    db.flush()
    row.active_revision_id = rev.id

    if plan.solvable:
        for step in plan_payload["steps"]:
            db.add(
                Ticket(
                    session_id=row.id,
                    revision_id=rev.id,
                    seq=step["seq"],
                    phase=step["phase"],
                    step_json=json.dumps(step, ensure_ascii=False),
                    status="pending",
                )
            )
        row.phase = "planned"
        row.summary_json = json.dumps(
            {
                "solvable": True,
                "pulls_before": plan.pulls_before,
                "pulls_after": plan.pulls_after,
                "pulls_total": plan.pulls_total,
                "reason": None,
            },
            ensure_ascii=False,
        )
    else:
        row.phase = "unsolvable"
        row.summary_json = json.dumps(
            {
                "solvable": False,
                "pulls_before": 0,
                "pulls_after": 0,
                "pulls_total": 0,
                "reason": plan.reason,
            },
            ensure_ascii=False,
        )
    return rev


def create_session(db: Session, payload: SessionCreate | dict[str, Any]) -> SessionRow:
    cfg = parse_config(payload)
    data = cfg.raw
    row = SessionRow(
        title=cfg.title[:128],
        config_json=json.dumps(data, ensure_ascii=False),
        phase="planned",
        seal_track=cfg.seal_name,
    )
    db.add(row)
    db.flush()
    yard = YardStateRow(
        session_id=row.id,
        lead_json=json.dumps(list(cfg.inbound), ensure_ascii=False),
        tracks_json=json.dumps({name: [] for name in cfg.track_names}, ensure_ascii=False),
        delivered_json="[]",
        sealed=False,
    )
    db.add(yard)
    _build_plan_and_tickets(db, row, cfg, source="create")
    plan_summary = json.loads(row.summary_json)
    add_event(
        db,
        row.id,
        "session_created",
        {
            "title": row.title,
            "tracks": [{"name": n, "capacity": c} for n, c in zip(cfg.track_names, cfg.capacities)],
            "inbound": list(cfg.inbound),
            "unload_order": list(cfg.order),
            "seal_track": cfg.seal_name,
            "solvable": plan_summary["solvable"],
            "pulls_before": plan_summary["pulls_before"],
            "pulls_total": plan_summary["pulls_total"],
            "reason": plan_summary.get("reason"),
        },
    )
    db.commit()
    db.refresh(row)
    return row


def seed_demo(db: Session) -> SessionRow:
    return create_session(db, SessionCreate(**DEMO_CONFIG))


def list_sessions(db: Session) -> list[SessionRow]:
    return list(db.scalars(select(SessionRow).order_by(SessionRow.created_at.desc())).all())


def delete_session(db: Session, session_id: str) -> None:
    row = get_session(db, session_id)
    db.delete(row)
    db.commit()


# ---------------------------------------------------------------------------
# 领单
# ---------------------------------------------------------------------------

def _active_tickets(db: Session, row: SessionRow, rev: PlanRevision) -> list[Ticket]:
    return list(
        db.scalars(
            select(Ticket)
            .where(Ticket.revision_id == rev.id)
            .order_by(Ticket.seq)
        ).all()
    )


def claim_next(db: Session, session_id: str) -> dict[str, Any]:
    row = get_session(db, session_id)
    if row.phase == "sealed":
        raise ApiError("SESSION_SEALED", "该演练已交检修并封道，此后禁止取放（领单也已停止）。", 409)
    if row.phase == "unsolvable":
        raise ApiError("SESSION_UNSOLVABLE", "本场景无解停发，没有可领的作业单；已确认车位保留。", 409)
    if row.phase not in ("planned", "running"):
        raise ApiError("BAD_PHASE", f"当前阶段 {row.phase} 不允许领单。", 409)

    rev = active_revision(db, row)
    if rev is None:
        raise ApiError("NO_PLAN", "会话尚未生成方案。", 409)

    claimed = db.scalar(
        select(Ticket)
        .where(Ticket.revision_id == rev.id, Ticket.status == "claimed")
        .limit(1)
    )
    if claimed is not None:
        raise ApiError(
            "TICKET_ALREADY_CLAIMED",
            f"每次只领一单：第 {claimed.seq + 1} 单（{json.loads(claimed.step_json)['car']}）已领未回报，"
            "请先回报移成或移未成。",
            409,
            detail={"ticket": ticket_view(claimed)},
        )

    nxt = db.scalar(
        select(Ticket)
        .where(
            Ticket.revision_id == rev.id,
            Ticket.phase == "before",
            Ticket.status.in_(["pending", "failed"]),
        )
        .order_by(Ticket.seq)
        .limit(1)
    )
    if nxt is None:
        before_all = list(
            db.scalars(
                select(Ticket).where(Ticket.revision_id == rev.id, Ticket.phase == "before")
            ).all()
        )
        before_done = [t for t in before_all if t.status == "succeeded"]
        if before_all and len(before_done) == len(before_all):
            raise ApiError(
                "BEFORE_PHASE_COMPLETE",
                "交检修前的单据已全部确认移成，现场满足封道条件时请调用交检修；"
                "封后段单据仅作续作方案展示，不再发放。",
                409,
            )
        if not before_all:
            raise ApiError(
                "BEFORE_PHASE_COMPLETE",
                "本方案交检修前无需牵车（待封股道建场时即为空），可直接申请交检修；"
                "封道后的续作走法见方案紫色步骤。",
                409,
            )
        raise ApiError("NO_DUE_TICKET", "当前没有可领的单据。", 409)

    nxt.status = "claimed"
    nxt.attempts += 1
    nxt.claim_token = f"claim-{nxt.id}-{nxt.attempts}"
    nxt.claimed_at = _now_naive()
    if row.phase == "planned":
        row.phase = "running"
    step = json.loads(nxt.step_json)
    add_event(
        db, row.id, "ticket_claimed",
        {"ticket_id": nxt.id, "seq": nxt.seq, "car": step.get("car"), "attempt": nxt.attempts},
    )
    db.commit()
    db.refresh(nxt)
    return {
        "ticket": ticket_view(nxt),
        "active_ticket": False,
        "message": f"已领第 {nxt.seq + 1} 单：{step.get('instruction')}",
    }


# ---------------------------------------------------------------------------
# 回报（幂等 + 确认后才更新车位）
# ---------------------------------------------------------------------------

def _pos_to_move(step: dict[str, Any]) -> domain.Move:
    def pos(p: dict[str, Any]) -> tuple:
        if p.get("type") == "lead":
            return ("lead",)
        if p.get("type") == "unload":
            return ("unload",)
        if p.get("type") == "track":
            return ("track", int(p["index"]))
        raise ApiError("BAD_STEP", f"方案步骤位置无法识别：{p}", 500)

    return domain.Move(car=str(step["car"]), src=pos(step["from"]), dst=pos(step["to"]))


def _report_view(rep: Report, t: Ticket, duplicate: bool, yard_after: Optional[dict]) -> dict[str, Any]:
    return {
        "id": rep.id,
        "ticket_id": t.id,
        "report_id": rep.report_id,
        "result": rep.result,
        "applied": bool(rep.applied),
        "duplicate": duplicate,
        "note": rep.note,
        "yard_after": yard_after,
        "ticket": ticket_view(t),
    }


def report_ticket(db: Session, ticket_id: str, req: ReportRequest) -> dict[str, Any]:
    t = db.get(Ticket, ticket_id)
    if t is None:
        raise ApiError("TICKET_NOT_FOUND", f"单据 {ticket_id} 不存在。", 404)
    row = t.session
    if row.phase == "sealed":
        raise ApiError("SESSION_SEALED", "已交检修封道，此后禁止取放与回报。", 409)

    cfg = parse_config(row.config_json)

    # 幂等 1：客户端幂等号已存在 -> 原样返回首次处理结果，不重记
    if req.report_id:
        prior = db.scalar(select(Report).where(Report.report_id == req.report_id).limit(1))
        if prior is not None:
            prior_ticket = db.get(Ticket, prior.ticket_id)
            yard_after = None
            if prior.applied and row.yard is not None:
                yard_after = yard_view(row.yard, cfg)
            return _report_view(prior, prior_ticket, True, yard_after)

    # 幂等 2：单据已确认移成 -> 任何重复回报都不再应用、不再计数
    if t.status == "succeeded":
        last = db.scalar(
            select(Report).where(Report.ticket_id == t.id).order_by(Report.created_at.desc()).limit(1)
        )
        yard_after = yard_view(row.yard, cfg) if row.yard else None
        if last is not None:
            return _report_view(last, t, True, yard_after)
        synth = Report(id="duplicate", ticket_id=t.id, result="success", applied=True)
        return _report_view(synth, t, True, yard_after)

    if t.status != "claimed":
        raise ApiError(
            "TICKET_NOT_CLAIMED",
            f"单据当前状态为 {t.status}，须先调用领单（或对移未成单据重新领单）再回报。",
            409,
        )

    yard_row = row.yard
    state = state_from_row(yard_row, cfg)
    step = json.loads(t.step_json)

    rep = Report(
        ticket_id=t.id,
        report_id=req.report_id,
        result=req.result,
        note=req.note,
        applied=False,
        detail_json="{}",
    )
    db.add(rep)
    db.flush()

    if req.result == "failure":
        # 未移成：车位原样保留，单据回到 failed，可从原位重新领单续排
        t.status = "failed"
        rep.applied = False
        rep.detail_json = json.dumps(
            {"yard_unchanged": domain.state_to_dict(state, cfg.track_names), "note": req.note},
            ensure_ascii=False,
        )
        add_event(
            db, row.id, "move_reported_failure",
            {"ticket_id": t.id, "seq": t.seq, "car": step.get("car"), "note": req.note},
        )
        db.commit()
        db.refresh(t)
        db.refresh(rep)
        return _report_view(rep, t, False, yard_view(yard_row, cfg))

    # success：先用当前已确认车位校验这一步是否真的能移成
    move = _pos_to_move(step)
    try:
        new_state = domain.apply_move(state, move, cfg.order, cfg.capacities)
    except domain.MoveError as exc:
        # 回报“移成”但现场对不上：不更新车位，单据置 failed 等待重领
        t.status = "failed"
        rep.applied = False
        rep.detail_json = json.dumps({"validation_error": str(exc)}, ensure_ascii=False)
        add_event(
            db, row.id, "move_confirm_rejected",
            {"ticket_id": t.id, "seq": t.seq, "error": str(exc)},
        )
        db.commit()
        db.refresh(t)
        db.refresh(rep)
        raise ApiError(
            "MOVE_NOT_CONFIRMED",
            f"移成回报未通过现场确认，车位未更新：{exc}。请核对后从原位重新领单续排。",
            409,
            detail={"ticket": ticket_view(t), "current_yard": yard_view(yard_row, cfg)},
        )

    # 确认移成：同一事务内更新现场、单据、计数与流水
    persist_state(yard_row, new_state, cfg)
    t.status = "succeeded"
    t.succeeded_at = _now_naive()
    rep.applied = True
    rep.detail_json = json.dumps(
        {"yard_after": domain.state_to_dict(new_state, cfg.track_names)}, ensure_ascii=False
    )
    if t.phase == "before":
        row.confirmed_pulls_before += 1
    row.confirmed_pulls_total += 1
    add_event(
        db, row.id, "move_confirmed",
        {
            "ticket_id": t.id,
            "seq": t.seq,
            "phase": t.phase,
            "car": step.get("car"),
            "instruction": step.get("instruction"),
            "confirmed_pulls_before": row.confirmed_pulls_before,
        },
    )
    db.commit()
    db.refresh(t)
    db.refresh(rep)
    return _report_view(rep, t, False, yard_view(yard_row, cfg))


# ---------------------------------------------------------------------------
# 交检修（封道闸门）
# ---------------------------------------------------------------------------

def handover(db: Session, session_id: str) -> dict[str, Any]:
    row = get_session(db, session_id)
    if row.phase == "sealed":
        raise ApiError("HANDOVER_ALREADY_SEALED", "该道已交付检修并封道，不能重复交检修；此后禁止取放。", 409)
    if row.phase == "unsolvable":
        raise ApiError("SESSION_UNSOLVABLE", "无解停发的会话不能交检修。", 409)

    cfg = parse_config(row.config_json)
    yard_row = row.yard
    state = state_from_row(yard_row, cfg)
    rev = active_revision(db, row)
    assert rev is not None

    gates: dict[str, Any] = {}

    # 闸门 1：待封道实空
    seal_cars = list(state.tracks[cfg.seal_index])
    gates["seal_track_empty"] = {"pass": not seal_cars, "seal_track": cfg.seal_name, "cars": seal_cars}
    if seal_cars:
        raise ApiError(
            "GATE_SEAL_NOT_EMPTY",
            f"待封股道 {cfg.seal_name} 上仍有车 {seal_cars}，必须先清空才能交检修。",
            409,
            detail={"gates": gates, "yard": yard_view(yard_row, cfg)},
        )

    # 闸门 2：没有未回报的单（交检修前段所有单据均已确认移成）
    before_tickets = _active_tickets(db, row, rev)
    open_tickets = [
        {"ticket_id": t.id, "seq": t.seq, "status": t.status, "car": json.loads(t.step_json).get("car")}
        for t in before_tickets
        if t.phase == "before" and t.status in ("pending", "claimed", "failed")
    ]
    gates["no_open_tickets"] = {"pass": not open_tickets, "open": open_tickets}
    if open_tickets:
        raise ApiError(
            "GATE_OPEN_TICKETS",
            "仍有未回报/未确认的作业单，每次只领一单且须回报完结后才能交检修。",
            409,
            detail={"gates": gates},
        )

    # 闸门 3：封道后仍能交齐 —— 以“当前已确认现场”为起点，禁用待封道重算最短续作
    other = tuple(i for i in range(len(cfg.track_names)) if i != cfg.seal_index)
    suffix = domain.solve_shortest(
        state, cfg.order, cfg.capacities, allowed_tracks=other, node_limit=200_000
    )
    gates["post_seal_deliverable"] = {
        "pass": suffix is not None,
        "tracks_available": [cfg.track_names[i] for i in other],
        "pulls_after_seal": len(suffix) if suffix is not None else None,
    }
    if suffix is None:
        raise ApiError(
            "GATE_POST_SEAL_INFEASIBLE",
            f"封掉 {cfg.seal_name} 后，仅用 {[cfg.track_names[i] for i in other]} 无法按单交齐余车，不能交检修。",
            409,
            detail={"gates": gates, "yard": yard_view(yard_row, cfg)},
        )

    # 三闸通过 -> 封道，会话进入终态；此后领单/回报/重排/移动一律 409
    yard_row.sealed = True
    row.phase = "sealed"
    post_steps = []
    delivered_prefix: tuple[str, ...] = state.delivered
    for i, mv in enumerate(suffix):
        d = mv.to_dict(cfg.track_names)
        d["seq"] = i
        d["phase"] = "after"
        d["pulls"] = 1
        # 指令位次按当前已交前缀计算
        mv2 = domain.Move(car=mv.car, src=mv.src, dst=mv.dst, _order_pos=len(delivered_prefix))
        d["instruction"] = mv2.to_dict(cfg.track_names)["instruction"]
        if mv.dst[0] == "unload":
            delivered_prefix = delivered_prefix + (mv.car,)
        post_steps.append(d)

    add_event(
        db, row.id, "maintenance_handover",
        {
            "seal_track": cfg.seal_name,
            "confirmed_pulls_before": row.confirmed_pulls_before,
            "pulls_before_plan": json.loads(rev.plan_json).get("pulls_before_maintenance"),
            "post_seal_pulls": len(suffix),
            "gates": gates,
        },
    )
    db.commit()
    db.refresh(row)

    post_seal_plan = {
        "solvable": True,
        "seal_track": cfg.seal_name,
        "pulls_after_seal": len(suffix),
        "steps": post_steps,
        "from_state": yard_view(yard_row, cfg),
        "note": "交检修封道后，按此续作即可用其余两股交齐全部余车；本演练台按规则在交检修后禁止取放，此段仅作方案留档与演示。",
    }
    return {
        "session": serialize_session(db, row),
        "handover": {
            "seal_track": cfg.seal_name,
            "handed_at": _iso(row.updated_at),
            "pulls_before_confirmed": row.confirmed_pulls_before,
            "gates": gates,
        },
        "post_seal_plan": post_seal_plan,
    }


# ---------------------------------------------------------------------------
# 从当前已确认车位重新排产（原位续排）
# ---------------------------------------------------------------------------

def replan(db: Session, session_id: str) -> dict[str, Any]:
    row = get_session(db, session_id)
    if row.phase == "sealed":
        raise ApiError("SESSION_SEALED", "已交检修封道，禁止再排产与取放。", 409)
    cfg = parse_config(row.config_json)
    rev = active_revision(db, row)
    if rev is not None:
        claimed = db.scalar(
            select(Ticket).where(Ticket.revision_id == rev.id, Ticket.status == "claimed").limit(1)
        )
        if claimed is not None:
            raise ApiError(
                "TICKET_ALREADY_CLAIMED",
                "有已领未回报的单，请先回报后再按当前车位重排。",
                409,
                detail={"ticket": ticket_view(claimed)},
            )
        for t in _active_tickets(db, row, rev):
            if t.status in ("pending", "failed"):
                t.status = "superseded"

    state = state_from_row(row.yard, cfg)
    plan = domain.plan_two_phase(state, cfg.order, cfg.capacities, cfg.track_names, cfg.seal_index)
    plan_payload = plan.to_dict(cfg.track_names, cfg.order, cfg.seal_name)

    rev_no = db.scalar(
        select(PlanRevision.revision_no)
        .where(PlanRevision.session_id == row.id)
        .order_by(PlanRevision.revision_no.desc())
        .limit(1)
    ) or 0
    new_rev = PlanRevision(
        session_id=row.id, revision_no=rev_no + 1, source="replan",
        plan_json=json.dumps(plan_payload, ensure_ascii=False),
    )
    db.add(new_rev)
    db.flush()
    row.active_revision_id = new_rev.id

    if plan.solvable:
        for step in plan_payload["steps"]:
            db.add(
                Ticket(
                    session_id=row.id, revision_id=new_rev.id, seq=step["seq"],
                    phase=step["phase"], step_json=json.dumps(step, ensure_ascii=False),
                    status="pending",
                )
            )
        if row.phase == "unsolvable":
            row.phase = "planned"
        row.summary_json = json.dumps(
            {"solvable": True, "pulls_before": plan.pulls_before, "pulls_after": plan.pulls_after,
             "pulls_total": plan.pulls_total, "reason": None},
            ensure_ascii=False,
        )
    else:
        row.phase = "unsolvable"
        row.summary_json = json.dumps(
            {"solvable": False, "pulls_before": 0, "pulls_after": 0, "pulls_total": 0,
             "reason": plan.reason},
            ensure_ascii=False,
        )

    add_event(
        db, row.id, "plan_replanned",
        {
            "revision_no": new_rev.revision_no,
            "solvable": plan.solvable,
            "pulls_before": plan.pulls_before,
            "pulls_total": plan.pulls_total,
            "current_yard": domain.state_to_dict(state, cfg.track_names),
            "reason": plan.reason,
        },
    )
    db.commit()
    db.refresh(row)
    return serialize_session(db, row)


def list_events(db: Session, session_id: str) -> list[dict[str, Any]]:
    get_session(db, session_id)
    events = db.scalars(
        select(AuditEvent).where(AuditEvent.session_id == session_id).order_by(AuditEvent.created_at.desc())
    ).all()
    return [
        {"id": e.id, "action": e.action, "detail": json.loads(e.detail_json or "{}"), "created_at": _iso(e.created_at)}
        for e in events
    ]
