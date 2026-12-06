"""回报并发裁决、回报号幂等/串号、移车后重发快照、旧 SQLite 卷兼容的回归测试。

对应修复任务：
- 同单 success/failure 并发相撞 -> 先入账的有效回报为准，落败相反回报零写入退回；
- 同一 report_id 重发本单原结果 -> duplicate=true，返回原流水与那次办理后的车位；
- 已占用 report_id 填到别单 -> 409 REPORT_ID_CONFLICT；
- 报未成后重领 -> 可回报新结果，旧失败号仍可按原流水重发；
- 旧 SQLite 卷里的已办回报（无新列、detail 存快照）也能这样重发。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import domain, models
from app.db import Base, get_db
from app.main import app
from tests.conftest import DEMO_PAYLOAD


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def create_session(client: TestClient) -> dict:
    r = client.post("/api/sessions", json=DEMO_PAYLOAD)
    assert r.status_code == 201, r.text
    return r.json()


def claim_ticket(client: TestClient, sid: str) -> dict:
    r = client.post(f"/api/sessions/{sid}/tickets/claim")
    assert r.status_code == 200, r.text
    return r.json()["ticket"]


def fire_concurrent(client: TestClient, tid: str, bodies: list[dict]) -> list[tuple[int, dict]]:
    """多线程同时向同一单打回报；返回与 bodies 同序的 (status, json)。"""
    barrier = threading.Barrier(len(bodies))
    results: list[tuple[int, dict] | None] = [None] * len(bodies)

    def worker(i: int, body: dict) -> None:
        barrier.wait(timeout=15)
        r = client.post(f"/api/tickets/{tid}/report", json=body)
        try:
            results[i] = (r.status_code, r.json())
        except Exception:  # noqa: BLE001
            results[i] = (r.status_code, {"raw": r.text})

    threads = [threading.Thread(target=worker, args=(i, b)) for i, b in enumerate(bodies)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(90)
    assert all(not th.is_alive() for th in threads), "并发回报线程超时未结束"
    return [r for r in results if r is not None]  # type: ignore[return-value]


@pytest.fixture
def slow_success_confirm(monkeypatch):
    """把“回报确认”路径里的 apply_move 加宽到 0.25s，确保两笔回报真的撞上临界区。

    只在调用方为 services.report_ticket 时 sleep；求解器内部的海量调用不受影响。
    """
    orig_apply = domain.apply_move

    def slow_apply(state, move, order, caps):
        caller = sys._getframe(1).f_code.co_name
        if caller == "report_ticket":
            time.sleep(0.25)
        return orig_apply(state, move, order, caps)

    monkeypatch.setattr(domain, "apply_move", slow_apply)
    return slow_apply


def _report_rows(SessionFactory, tid: str):
    db = SessionFactory()
    try:
        return db.query(models.Report).filter_by(ticket_id=tid).order_by(models.Report.id).all()
    finally:
        db.close()


def _settlement_events(SessionFactory, sid: str) -> list[models.AuditEvent]:
    db = SessionFactory()
    try:
        return (
            db.query(models.AuditEvent)
            .filter(
                models.AuditEvent.session_id == sid,
                models.AuditEvent.action.in_(["move_confirmed", "move_reported_failure"]),
            )
            .all()
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 1) 成败相撞：先入账为准，状态/车位/牵数/流水始终一致，落败笔零写入
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("round_i", range(6))
def test_concurrent_success_failure_collision_consistent(
    client, SessionFactory, slow_success_confirm, round_i
):
    s = create_session(client)
    sid = s["id"]
    t0 = claim_ticket(client, sid)
    tid = t0["id"]
    assert t0["seq"] == 0

    results = fire_concurrent(
        client,
        tid,
        [
            {"result": "success", "report_id": f"race-ok-{round_i}"},
            {"result": "failure", "report_id": f"race-no-{round_i}"},
        ],
    )

    statuses = sorted(code for code, _ in results)
    assert statuses.count(200) == 1, results
    losers = [(code, body) for code, body in results if code != 200]
    assert losers, results
    loser_code = losers[0][1].get("code")
    assert loser_code in {"TICKET_REPORT_CONFLICT", "TICKET_NOT_CLAIMED", "REPORT_IN_PROGRESS"}, results

    # 最终现场与单据结论必须自洽：绝不允许“车已上股道、单据变回 failed”
    s2 = client.get(f"/api/sessions/{sid}").json()
    t0_now = next(t for t in s2["tickets"] if t["id"] == tid)
    yard = s2["yard"]
    if t0_now["status"] == "succeeded":
        assert yard["tracks"]["T2"] == ["C01"]
        assert yard["lead"][0] == "C02"
        assert s2["confirmed_pulls_before"] == 1
        assert s2["confirmed_pulls_total"] == 1
        winner_body = next(body for code, body in results if code == 200)
        assert winner_body["result"] == "success" and winner_body["applied"] is True
    elif t0_now["status"] == "failed":
        assert yard["tracks"]["T2"] == []
        assert yard["lead"][0] == "C01"
        assert s2["confirmed_pulls_before"] == 0
        assert s2["confirmed_pulls_total"] == 0
        winner_body = next(body for code, body in results if code == 200)
        assert winner_body["result"] == "failure" and winner_body["applied"] is False
    else:  # pragma: no cover
        pytest.fail(f"相撞后单据状态异常：{t0_now['status']}")

    # 流水：竞争的两笔只允许先入账的那笔落一行；审计结算事件也恰好一条
    reps = _report_rows(SessionFactory, tid)
    assert len(reps) == 1, [(r.report_id, r.result, r.applied) for r in reps]
    expected_result = "success" if t0_now["status"] == "succeeded" else "failure"
    assert reps[0].result == expected_result
    events = _settlement_events(SessionFactory, sid)
    assert len(events) == 1, [e.action for e in events]


def test_same_report_id_concurrent_pair_is_duplicate_not_double_apply(client, slow_success_confirm):
    """两笔并发带同一 report_id：唯一号只可能落一条流水，第二笔按重复返回。"""
    s = create_session(client)
    sid = s["id"]
    tid = claim_ticket(client, sid)["id"]

    results = fire_concurrent(
        client,
        tid,
        [
            {"result": "success", "report_id": "shared-race-id"},
            {"result": "success", "report_id": "shared-race-id"},
        ],
    )
    # 两笔都应得到 200（其中一笔是首次办理，另一笔是同号重发/库约束兜底）
    assert all(code == 200 for code, _ in results), results
    bodies = [b for _, b in results]
    assert sum(1 for b in bodies if b.get("duplicate") is False) == 1
    assert sum(1 for b in bodies if b.get("duplicate") is True) == 1
    s2 = client.get(f"/api/sessions/{sid}").json()
    assert s2["tickets"][0]["status"] == "succeeded"
    assert s2["yard"]["tracks"]["T2"] == ["C01"]
    assert s2["confirmed_pulls_total"] == 1


def test_n_way_concurrent_reports_only_one_flow_settles(client, SessionFactory, slow_success_confirm):
    """4 笔回报（2 成功不同号 + 2 失败不同号）同时撞同一单：只有一笔真实入账。"""
    s = create_session(client)
    sid = s["id"]
    tid = claim_ticket(client, sid)["id"]

    bodies = [
        {"result": "success", "report_id": "nway-ok-1"},
        {"result": "failure", "report_id": "nway-no-1"},
        {"result": "success", "report_id": "nway-ok-2"},
        {"result": "failure", "report_id": "nway-no-2"},
    ]
    results = fire_concurrent(client, tid, bodies)
    assert len(results) == 4
    # 每一笔都必须得到明确 HTTP 答复（200 办理/重复，或 409 冲突/未领），无 5xx
    assert all(code in (200, 409) for code, _ in results), results
    assert all(code != 500 for code, _ in results)

    s2 = client.get(f"/api/sessions/{sid}").json()
    tnow = next(t for t in s2["tickets"] if t["id"] == tid)
    # 状态与现场必须自洽
    if tnow["status"] == "succeeded":
        assert s2["yard"]["tracks"]["T2"] == ["C01"] and s2["confirmed_pulls_total"] == 1
    else:
        assert tnow["status"] == "failed"
        assert s2["yard"]["tracks"]["T2"] == [] and s2["confirmed_pulls_total"] == 0

    reps = _report_rows(SessionFactory, tid)
    assert len(reps) == 1, [(r.report_id, r.result) for r in reps]
    events = _settlement_events(SessionFactory, sid)
    assert len(events) == 1
    # 至少有一笔 200 是真正首次办理（duplicate=false）
    assert any(code == 200 and body.get("duplicate") is False for code, body in results)


# ---------------------------------------------------------------------------
# 2) 移车后用同一回报号重发本单原结果 -> 重复 + 原流水 + 那次办理后的车位
# ---------------------------------------------------------------------------

def test_resend_same_report_id_after_more_moves_returns_original_snapshot(client, SessionFactory):
    s = create_session(client)
    sid = s["id"]
    t0 = claim_ticket(client, sid)
    tid = t0["id"]

    r0 = client.post(f"/api/tickets/{tid}/report",
                     json={"result": "success", "report_id": "SNAP-AFTER-0"})
    assert r0.status_code == 200, r0.text
    first = r0.json()
    assert first["duplicate"] is False and first["applied"] is True
    assert first["yard_after"]["tracks"]["T2"] == ["C01"]
    original_row_id = first["id"]

    # 再按方案确认两步：seq1 C02->T1；seq2 C03->T2（T2 栈顶变 C03）
    t1 = claim_ticket(client, sid)
    r1 = client.post(f"/api/tickets/{t1['id']}/report", json={"result": "success"})
    assert r1.status_code == 200, r1.text
    t2 = claim_ticket(client, sid)
    r2 = client.post(f"/api/tickets/{t2['id']}/report", json={"result": "success"})
    assert r2.status_code == 200, r2.text

    now = client.get(f"/api/sessions/{sid}").json()
    assert now["confirmed_pulls_total"] == 3
    assert now["yard"]["tracks"]["T1"] == ["C02"]
    assert now["yard"]["tracks"]["T2"] == ["C03", "C01"]  # 当前车位已远离第一次办理

    # 用原回报号重发本单原结果
    rr = client.post(f"/api/tickets/{tid}/report",
                     json={"result": "success", "report_id": "SNAP-AFTER-0"})
    assert rr.status_code == 200, rr.text
    j = rr.json()
    assert j["duplicate"] is True
    assert j["id"] == original_row_id          # 返回原流水行
    assert j["report_id"] == "SNAP-AFTER-0"
    assert j["result"] == "success" and j["applied"] is True
    assert j["ticket"]["id"] == tid
    # 关键：yard_after 是“那次办理后”的快照，而不是当前车位
    assert j["yard_after"]["tracks"]["T2"] == ["C01"]
    assert j["yard_after"]["tracks"]["T1"] == []
    assert j["yard_after"]["lead"][0] == "C02"

    # 重发不新增流水、不重复计数
    reps = _report_rows(SessionFactory, tid)
    assert len(reps) == 1
    after = client.get(f"/api/sessions/{sid}").json()
    assert after["confirmed_pulls_total"] == 3


# ---------------------------------------------------------------------------
# 3) 报未成 -> 重领 -> 新结果；旧失败回报号仍可重发原结论与当时车位
# ---------------------------------------------------------------------------

def test_failure_reclaim_new_result_and_old_failure_id_replay(client, SessionFactory):
    s = create_session(client)
    sid = s["id"]
    tid = claim_ticket(client, sid)["id"]

    rf = client.post(f"/api/tickets/{tid}/report",
                     json={"result": "failure", "report_id": "FAIL-OLD-1", "note": "道岔未到位"})
    assert rf.status_code == 200 and rf.json()["applied"] is False
    assert rf.json()["yard_after"]["tracks"]["T2"] == []

    # 未重领直接回报 -> 仍按原契约 409 TICKET_NOT_CLAIMED
    r_stale = client.post(f"/api/tickets/{tid}/report", json={"result": "success"})
    assert r_stale.status_code == 409 and r_stale.json()["code"] == "TICKET_NOT_CLAIMED"

    # 重领同一单：attempts=2，可回报新结果
    rc = client.post(f"/api/sessions/{sid}/tickets/claim").json()["ticket"]
    assert rc["id"] == tid and rc["attempts"] == 2 and rc["status"] == "claimed"
    rs = client.post(f"/api/tickets/{tid}/report",
                     json={"result": "success", "report_id": "SUCCESS-NEW-1"})
    assert rs.status_code == 200 and rs.json()["applied"] is True
    assert rs.json()["yard_after"]["tracks"]["T2"] == ["C01"]

    s2 = client.get(f"/api/sessions/{sid}").json()
    assert s2["tickets"][0]["status"] == "succeeded"
    assert s2["confirmed_pulls_total"] == 1
    assert s2["yard"]["tracks"]["T2"] == ["C01"]

    # 重发旧失败号：标重复，返回原失败流水 + 失败当时（未动）车位
    rf2 = client.post(f"/api/tickets/{tid}/report",
                      json={"result": "failure", "report_id": "FAIL-OLD-1"})
    assert rf2.status_code == 200, rf2.text
    jf = rf2.json()
    assert jf["duplicate"] is True and jf["result"] == "failure" and jf["applied"] is False
    assert jf["report_id"] == "FAIL-OLD-1"
    assert jf["yard_after"]["tracks"]["T2"] == [] and jf["yard_after"]["lead"][0] == "C01"

    # 重发新成功号：返回成功办理后的快照
    rs2 = client.post(f"/api/tickets/{tid}/report",
                      json={"result": "success", "report_id": "SUCCESS-NEW-1"})
    assert rs2.status_code == 200
    js = rs2.json()
    assert js["duplicate"] is True and js["result"] == "success"
    assert js["yard_after"]["tracks"]["T2"] == ["C01"]

    # 该单只有两条真实流水（失败 + 成功），所有重发均未增行（按回报号集合核对，
    # 不依赖随机主键顺序）
    reps = _report_rows(SessionFactory, tid)
    assert sorted((r.report_id, r.result, bool(r.applied)) for r in reps) == sorted([
        ("FAIL-OLD-1", "failure", False),
        ("SUCCESS-NEW-1", "success", True),
    ])
    assert client.get(f"/api/sessions/{sid}").json()["confirmed_pulls_total"] == 1


# ---------------------------------------------------------------------------
# 4) 回报号串号：已占用号填到别单（含别的会话）必须冲突且零改动
# ---------------------------------------------------------------------------

def test_occupied_report_id_on_another_ticket_conflicts(client, SessionFactory):
    s = create_session(client)
    sid = s["id"]
    t0 = claim_ticket(client, sid)
    r0 = client.post(f"/api/tickets/{t0['id']}/report",
                     json={"result": "success", "report_id": "CROSS-ID-1"})
    assert r0.status_code == 200

    t1 = claim_ticket(client, sid)  # seq1
    assert t1["seq"] == 1
    r = client.post(f"/api/tickets/{t1['id']}/report",
                    json={"result": "success", "report_id": "CROSS-ID-1"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["code"] == "REPORT_ID_CONFLICT"
    assert body["detail"]["report_id"] == "CROSS-ID-1"
    assert body["detail"]["occupied_by"]["ticket_id"] == t0["id"]
    assert body["detail"]["occupied_by"]["seq"] == 0
    assert body["detail"]["requested_ticket_id"] == t1["id"]

    # 别单仍 claimed、现场未动、没有为别单新增流水
    s2 = client.get(f"/api/sessions/{sid}").json()
    assert next(t for t in s2["tickets"] if t["id"] == t1["id"])["status"] == "claimed"
    assert s2["yard"]["tracks"]["T1"] == []
    reps_t1 = _report_rows(SessionFactory, t1["id"])
    assert reps_t1 == []
    all_reps = SessionFactory().query(models.Report).filter_by(report_id="CROSS-ID-1").all()
    assert len(all_reps) == 1 and all_reps[0].ticket_id == t0["id"]

    # 跨会话占用同样冲突（report_id 全局唯一）
    s_other = create_session(client)
    t_other = claim_ticket(client, s_other["id"])
    r2 = client.post(f"/api/tickets/{t_other['id']}/report",
                     json={"result": "failure", "report_id": "CROSS-ID-1"})
    assert r2.status_code == 409 and r2.json()["code"] == "REPORT_ID_CONFLICT"
    assert client.get(f"/api/sessions/{s_other['id']}").json()["tickets"][0]["status"] == "claimed"


# ---------------------------------------------------------------------------
# 5) 旧 SQLite 卷：旧版本写入的已办回报（含历史快照明细）可被新代码重发/判冲突
# ---------------------------------------------------------------------------

def _build_legacy_volume(db_file: Path) -> str:
    """按既有 6 表结构造一个“旧版本留下的 SQLite 卷”，返回会话 id。"""
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    db = factory()
    try:
        cfg = DEMO_PAYLOAD
        sid = "oldsess0001"
        rev_id = "oldrev0001"
        t0_id = "oldticket01"
        t1_id = "oldticket02"
        db.add(models.SessionRow(
            id=sid, title="旧版本持久化卷", config_json=json.dumps(cfg, ensure_ascii=False),
            phase="running", seal_track="T3", active_revision_id=rev_id,
            summary_json=json.dumps({"solvable": True, "pulls_before": 8, "pulls_total": 13}),
            confirmed_pulls_before=1, confirmed_pulls_total=1,
        ))
        db.add(models.PlanRevision(
            id=rev_id, session_id=sid, revision_no=1, source="create",
            plan_json=json.dumps({
                "solvable": True, "reason": None, "seal_track": "T3",
                "pulls_before_maintenance": 1, "pulls_after_seal": 5, "pulls_total": 6,
                "steps": [], "trace": [],
            }, ensure_ascii=False),
        ))
        db.add(models.YardStateRow(
            session_id=sid,
            lead_json=json.dumps(["C02", "C03", "C04", "C05", "C06", "C07"]),
            tracks_json=json.dumps({"T1": [], "T2": ["C01"], "T3": []}),
            delivered_json="[]", sealed=False,
        ))
        step0 = {
            "seq": 0, "phase": "before", "car": "C01", "kind": "lead_to_track",
            "from": {"type": "lead"}, "to": {"type": "track", "index": 1, "name": "T2"},
            "instruction": "从道口牵出 C01，推入 T2",
        }
        db.add(models.Ticket(
            id=t0_id, session_id=sid, revision_id=rev_id, seq=0, phase="before",
            step_json=json.dumps(step0, ensure_ascii=False), status="succeeded",
            attempts=1, claim_token=f"claim-{t0_id}-1",
        ))
        # 旧版本成功回报：detail 里存了当时 yard_after 快照
        old_snapshot = {
            "lead": ["C02", "C03", "C04", "C05", "C06", "C07"],
            "tracks": {"T1": [], "T2": ["C01"], "T3": []},
            "delivered": [],
        }
        db.add(models.Report(
            id="oldreport01", ticket_id=t0_id, report_id="OLDVOL-RID-1",
            result="success", note=None, applied=True,
            detail_json=json.dumps({"yard_after": old_snapshot}, ensure_ascii=False),
        ))
        step1 = {
            "seq": 1, "phase": "before", "car": "C02", "kind": "lead_to_track",
            "from": {"type": "lead"}, "to": {"type": "track", "index": 0, "name": "T1"},
            "instruction": "从道口牵出 C02，推入 T1",
        }
        db.add(models.Ticket(
            id=t1_id, session_id=sid, revision_id=rev_id, seq=1, phase="before",
            step_json=json.dumps(step1, ensure_ascii=False), status="claimed",
            attempts=1, claim_token=f"claim-{t1_id}-1",
        ))
        db.commit()
        return sid
    finally:
        db.close()
        engine.dispose()


def test_legacy_sqlite_volume_replay_and_conflict(tmp_path):
    db_file = tmp_path / "legacy_yard.db"
    sid = _build_legacy_volume(db_file)

    legacy_engine = create_engine(
        f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False}
    )
    LegacyFactory = sessionmaker(bind=legacy_engine, autoflush=False, autocommit=False, expire_on_commit=False)

    def _override_get_db():
        db = LegacyFactory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(app) as c:
            # 健康与旧卷会话可读
            assert c.get("/health").status_code == 200
            g = c.get(f"/api/sessions/{sid}")
            assert g.status_code == 200, g.text
            assert g.json()["yard"]["tracks"]["T2"] == ["C01"]

            # 旧卷里的已办回报用原回报号重发 -> 重复 + 原流水 + 当时快照
            r = c.post("/api/tickets/oldticket01/report",
                       json={"result": "success", "report_id": "OLDVOL-RID-1"})
            assert r.status_code == 200, r.text
            j = r.json()
            assert j["duplicate"] is True
            assert j["id"] == "oldreport01"
            assert j["report_id"] == "OLDVOL-RID-1"
            assert j["result"] == "success" and j["applied"] is True
            assert j["created_at"] is not None
            assert j["yard_after"]["tracks"]["T2"] == ["C01"]
            assert j["yard_after"]["lead"][0] == "C02"

            # 旧回报号填到旧卷里的别单 -> 冲突
            r2 = c.post("/api/tickets/oldticket02/report",
                        json={"result": "success", "report_id": "OLDVOL-RID-1"})
            assert r2.status_code == 409
            assert r2.json()["code"] == "REPORT_ID_CONFLICT"
            assert r2.json()["detail"]["occupied_by"]["ticket_id"] == "oldticket01"

            # 重发与冲突均未改动旧卷现场/计数/流水
            g2 = c.get(f"/api/sessions/{sid}").json()
            assert g2["yard"]["tracks"]["T2"] == ["C01"]
            assert g2["confirmed_pulls_total"] == 1
            db = LegacyFactory()
            try:
                assert db.query(models.Report).filter_by(report_id="OLDVOL-RID-1").count() == 1
                t1 = db.get(models.Ticket, "oldticket02")
                assert t1.status == "claimed"
            finally:
                db.close()
    finally:
        app.dependency_overrides.clear()
        legacy_engine.dispose()


def test_legacy_volume_db_file_is_plain_sqlite(tmp_path):
    """旧卷就是普通 SQLite 文件，可用标准库 sqlite3 打开（模拟运维直接挂卷）。"""
    import sqlite3

    db_file = tmp_path / "legacy_plain.db"
    _build_legacy_volume(db_file)
    con = sqlite3.connect(db_file)
    try:
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"sessions", "tickets", "reports", "yard_state", "plan_revisions", "audit_events"} <= tables
        n = con.execute("SELECT COUNT(*) FROM reports WHERE report_id='OLDVOL-RID-1'").fetchone()[0]
        assert n == 1
    finally:
        con.close()
