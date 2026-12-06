"""HTTP 层与 SQLite 状态机的集成测试。"""
from __future__ import annotations

import json

from tests.conftest import DEMO_PAYLOAD, UNSOLVABLE_PAYLOAD, run_all_before


def test_docs_and_root_and_health(client):
    assert client.get("/health").status_code == 200
    r = client.get("/docs")
    assert r.status_code == 200 and "swagger" in r.text.lower()
    r = client.get("/")
    assert r.status_code == 200 and "调车" in r.text


def test_create_demo_plan_and_full_handover(client):
    r = client.post("/api/sessions", json=DEMO_PAYLOAD)
    assert r.status_code == 201, r.text
    s = r.json()
    sid = s["id"]
    assert s["phase"] == "planned"
    assert (s["plan"]["pulls_before_maintenance"], s["plan"]["pulls_after_seal"],
            s["plan"]["pulls_total"]) == (8, 5, 13)
    assert len(s["tickets"]) == 13
    assert sum(t["phase"] == "before" for t in s["tickets"]) == 8

    # 未领完即交检修 -> 闸门拦截
    r = client.post(f"/api/sessions/{sid}/handover")
    assert r.status_code == 409 and r.json()["code"] == "GATE_OPEN_TICKETS"

    s = run_all_before(client, sid)
    assert s["phase"] == "running"
    assert s["confirmed_pulls_before"] == 8
    assert s["yard"]["tracks"]["T3"] == []
    assert s["yard"]["delivered"] == ["C07", "C05"]

    r = client.post(f"/api/sessions/{sid}/handover")
    assert r.status_code == 200, r.text
    h = r.json()
    assert all(g["pass"] for g in h["handover"]["gates"].values())
    assert h["post_seal_plan"]["pulls_after_seal"] == 5
    assert h["session"]["phase"] == "sealed"
    assert h["session"]["yard"]["sealed"] is True

    # 封道后一切取放/回报/重复封道均被禁止
    assert client.post(f"/api/sessions/{sid}/tickets/claim").status_code == 409
    assert client.post(f"/api/sessions/{sid}/handover").status_code == 409
    after_ticket = [t for t in s["tickets"] if t["phase"] == "after"][0]
    rr = client.post(f"/api/tickets/{after_ticket['id']}/report", json={"result": "success"})
    assert rr.status_code == 409 and rr.json()["code"] == "SESSION_SEALED"

    # 事件流已记录关键动作
    ev = client.get(f"/api/sessions/{sid}/events").json()
    actions = {e["action"] for e in ev}
    assert {"session_created", "ticket_claimed", "move_confirmed",
            "maintenance_handover"} <= actions


def test_failure_keeps_position_and_report_is_idempotent(client):
    r = client.post("/api/sessions", json=DEMO_PAYLOAD)
    sid = r.json()["id"]

    r = client.post(f"/api/sessions/{sid}/tickets/claim")
    assert r.status_code == 200
    t0 = r.json()["ticket"]
    tid = t0["id"]
    assert t0["seq"] == 0 and t0["status"] == "claimed"

    # 一次只能领一单
    r2 = client.post(f"/api/sessions/{sid}/tickets/claim")
    assert r2.status_code == 409 and r2.json()["code"] == "TICKET_ALREADY_CLAIMED"

    # 移未成：车位不变，单据 failed
    rf = client.post(f"/api/tickets/{tid}/report",
                     json={"result": "failure", "note": "道岔未到位"})
    assert rf.status_code == 200 and rf.json()["applied"] is False
    s = client.get(f"/api/sessions/{sid}").json()
    assert s["yard"]["lead"][0] == "C01"
    assert s["yard"]["tracks"]["T2"] == []
    assert s["tickets"][0]["status"] == "failed"
    assert s["confirmed_pulls_total"] == 0

    # 未领单直接回报 -> 409
    r = client.post(f"/api/tickets/{tid}/report", json={"result": "success"})
    assert r.status_code == 409 and r.json()["code"] == "TICKET_NOT_CLAIMED"

    # 从原位重新领同一单（attempts 增加），成功回报带幂等号
    rc = client.post(f"/api/sessions/{sid}/tickets/claim").json()["ticket"]
    assert rc["id"] == tid and rc["attempts"] == 2 and rc["status"] == "claimed"
    rs = client.post(f"/api/tickets/{tid}/report",
                     json={"result": "success", "report_id": "idem-001"})
    assert rs.status_code == 200 and rs.json()["applied"] is True and rs.json()["duplicate"] is False

    # 相同 report_id 重报：不重复应用
    rs2 = client.post(f"/api/tickets/{tid}/report",
                      json={"result": "success", "report_id": "idem-001"})
    assert rs2.status_code == 200 and rs2.json()["duplicate"] is True
    # 已成功单无幂等号再报：同样幂等
    rs3 = client.post(f"/api/tickets/{tid}/report", json={"result": "success"})
    assert rs3.status_code == 200 and rs3.json()["duplicate"] is True

    s = client.get(f"/api/sessions/{sid}").json()
    assert s["confirmed_pulls_before"] == 1 and s["confirmed_pulls_total"] == 1
    assert s["yard"]["tracks"]["T2"] == ["C01"]  # 第一步 C01 推入 T2 道口端
    # reports 流水只有两条（failure + success），重报未新增
    events = client.get(f"/api/sessions/{sid}/events").json()
    assert sum(1 for e in events if e["action"] == "move_confirmed") == 1


def test_zero_prefix_session_can_handover_directly(client):
    payload = {
        "title": "单车直交",
        "tracks": [{"name": "T1", "capacity": 2}, {"name": "T2", "capacity": 2},
                   {"name": "T3", "capacity": 2}],
        "inbound": ["A"],
        "unload_order": ["A"],
        "seal_track": "T3",
    }
    s = client.post("/api/sessions", json=payload).json()
    assert s["plan"]["pulls_before_maintenance"] == 0
    assert s["plan"]["pulls_total"] == 1
    assert [t for t in s["tickets"] if t["phase"] == "before"] == []
    assert len([t for t in s["tickets"] if t["phase"] == "after"]) == 1
    r = client.post(f"/api/sessions/{s['id']}/tickets/claim")
    assert r.status_code == 409 and r.json()["code"] == "BEFORE_PHASE_COMPLETE"
    h = client.post(f"/api/sessions/{s['id']}/handover")
    assert h.status_code == 200, h.text
    assert h.json()["post_seal_plan"]["pulls_after_seal"] == 1


def test_unsolvable_session_stops_issuing_and_keeps_state(client):
    r = client.post("/api/sessions", json=UNSOLVABLE_PAYLOAD)
    assert r.status_code == 201
    s = r.json()
    assert s["phase"] == "unsolvable"
    assert s["plan"]["solvable"] is False
    assert s["tickets"] == []
    assert s["yard"]["lead"] == [f"C{i:02d}" for i in range(1, 8)]  # 保留初始车位
    sid = s["id"]
    assert client.post(f"/api/sessions/{sid}/tickets/claim").status_code == 409
    assert client.post(f"/api/sessions/{sid}/handover").status_code == 409
    # 仍可查询、可删除
    assert client.get(f"/api/sessions/{sid}").status_code == 200
    assert client.delete(f"/api/sessions/{sid}").status_code == 200
    assert client.get(f"/api/sessions/{sid}").status_code == 404


def test_validation_errors(client):
    bad_order = {**DEMO_PAYLOAD, "unload_order": ["C01", "C02"]}
    r = client.post("/api/sessions", json=bad_order)
    assert r.status_code == 422 and r.json()["code"] == "BAD_ORDER_LENGTH"

    bad_set = {**DEMO_PAYLOAD, "unload_order": ["C01", "C02", "C03", "C04", "C05", "C06", "C99"]}
    r = client.post("/api/sessions", json=bad_set)
    assert r.status_code == 422 and r.json()["code"] == "BAD_ORDER_SET"

    bad_seal = {**DEMO_PAYLOAD, "seal_track": "T9"}
    r = client.post("/api/sessions", json=bad_seal)
    assert r.status_code == 422 and r.json()["code"] == "BAD_SEAL_TRACK"

    dup_name = {**DEMO_PAYLOAD, "tracks": [
        {"name": "T1", "capacity": 3}, {"name": "T1", "capacity": 2}, {"name": "T3", "capacity": 2}]}
    r = client.post("/api/sessions", json=dup_name)
    assert r.status_code == 422 and r.json()["code"] == "DUP_TRACK_NAME"

    too_many = {**DEMO_PAYLOAD, "inbound": [f"C{i}" for i in range(8)]}
    r = client.post("/api/sessions", json=too_many)
    assert r.status_code == 422  # Pydantic max_length=7


def test_replan_from_confirmed_position_then_handover(client):
    r = client.post("/api/sessions", json=DEMO_PAYLOAD)
    sid = r.json()["id"]
    # 确认第一步后重排
    c = client.post(f"/api/sessions/{sid}/tickets/claim").json()["ticket"]
    assert client.post(f"/api/tickets/{c['id']}/report", json={"result": "success"}).status_code == 200
    r = client.post(f"/api/sessions/{sid}/replan")
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["plan"]["revision_no"] == 2
    assert s["plan"]["revision_id"]
    # 旧未结单已作废，新方案单据齐全
    assert all(t["status"] == "pending" for t in s["tickets"] if t["phase"] == "before")
    # 有已领未报单时禁止重排
    client.post(f"/api/sessions/{sid}/tickets/claim")
    r = client.post(f"/api/sessions/{sid}/replan")
    assert r.status_code == 409 and r.json()["code"] == "TICKET_ALREADY_CLAIMED"
    # 回报后跑完新的前段并封道
    active = client.get(f"/api/sessions/{sid}").json()
    claimed = [t for t in active["tickets"] if t["status"] == "claimed"][0]
    client.post(f"/api/tickets/{claimed['id']}/report", json={"result": "success"})
    s = run_all_before(client, sid)
    h = client.post(f"/api/sessions/{sid}/handover")
    assert h.status_code == 200, h.text
    assert h.json()["handover"]["gates"]["post_seal_deliverable"]["pass"] is True


def test_handover_gate_seal_not_empty_via_db(client, SessionFactory):
    r = client.post("/api/sessions", json=DEMO_PAYLOAD)
    sid = r.json()["id"]
    # 直接在 SQLite 现场里给待封 T3 塞一辆车（模拟现场与计划不符）
    db = SessionFactory()
    try:
        from app.models import YardStateRow
        row = db.get(YardStateRow, sid)
        tracks = json.loads(row.tracks_json)
        tracks["T3"] = ["C09"]
        row.tracks_json = json.dumps(tracks, ensure_ascii=False)
        db.commit()
    finally:
        db.close()
    r = client.post(f"/api/sessions/{sid}/handover")
    assert r.status_code == 409 and r.json()["code"] == "GATE_SEAL_NOT_EMPTY"
    assert r.json()["detail"]["gates"]["seal_track_empty"]["cars"] == ["C09"]


def test_persistence_rows_written(client, SessionFactory):
    r = client.post("/api/sessions", json=DEMO_PAYLOAD)
    sid = r.json()["id"]
    c = client.post(f"/api/sessions/{sid}/tickets/claim").json()["ticket"]
    client.post(f"/api/tickets/{c['id']}/report", json={"result": "success", "report_id": "persist-1"})
    db = SessionFactory()
    try:
        from app.models import SessionRow, Ticket, Report, AuditEvent, YardStateRow, PlanRevision
        assert db.get(SessionRow, sid) is not None
        assert db.query(Ticket).filter_by(session_id=sid).count() == 13
        assert db.query(PlanRevision).filter_by(session_id=sid).count() == 1
        assert db.query(Report).filter_by(report_id="persist-1").count() == 1
        assert db.query(AuditEvent).filter_by(session_id=sid).count() >= 3
        yard = db.get(YardStateRow, sid)
        assert json.loads(yard.tracks_json)["T2"] == ["C01"]
    finally:
        db.close()


def test_list_sessions_includes_created(client):
    client.post("/api/sessions", json=DEMO_PAYLOAD)
    r = client.get("/api/sessions")
    assert r.status_code == 200 and len(r.json()) >= 1
    assert {s["phase"] for s in r.json()} & {"planned", "running", "sealed", "unsolvable"}
