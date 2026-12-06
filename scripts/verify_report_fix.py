#!/usr/bin/env python3
"""修复点在线核验：对运行中的服务真实并发打回报，核对三类问题已修复。

用法：
    # 先启动服务（与 Dockerfile 相同的启动命令）：
    DB_PATH=/tmp/yard-live/yard.db python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
    # 另开终端：
    python3 scripts/verify_report_fix.py http://127.0.0.1:8000

覆盖：
  1) 成败相撞：同一单并发 success/failure 多轮 —— 先入账为准，
     最终车位/单据/牵数/流水自洽，落败笔 4xx 且零流水；
  2) 串号：已占用 report_id 填到别单 -> 409 REPORT_ID_CONFLICT；
  3) 移车后重发：同 report_id 重发本单原结果 -> duplicate=true，
     返回原流水与那次办理后的车位快照（不是当前车位）；
  4) 报未成 -> 重领 -> 新结果；旧失败号仍可重发原结论。

纯标准库；若设置 DB_PATH 且库文件可访问，额外用 sqlite3 核对流水行数。
退出码 0 = 全部核验通过。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8000")

PAYLOAD = {
    "title": "回报修复在线核验",
    "tracks": [
        {"name": "T1", "capacity": 3},
        {"name": "T2", "capacity": 2},
        {"name": "T3", "capacity": 2},
    ],
    "inbound": ["C01", "C02", "C03", "C04", "C05", "C06", "C07"],
    "unload_order": ["C07", "C05", "C03", "C01", "C06", "C04", "C02"],
    "seal_track": "T3",
}

checks_passed = 0
checks_failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global checks_passed, checks_failed
    if cond:
        checks_passed += 1
        print(f"  [PASS] {name} {detail}")
    else:
        checks_failed += 1
        print(f"  [FAIL] {name} {detail}")


def call(method: str, path: str, body=None, timeout: float = 30.0):
    url = BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"raw": raw}


def wait_health(timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, body = call("GET", "/health")
            if status == 200 and body.get("status") == "ok":
                print(f"[ok] 服务健康：{BASE}/health")
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    raise RuntimeError(f"服务未就绪：{BASE}")


def create_session() -> dict:
    status, s = call("POST", "/api/sessions", PAYLOAD)
    assert status == 201, (status, s)
    return s


def claim(sid: str) -> dict:
    status, body = call("POST", f"/api/sessions/{sid}/tickets/claim")
    assert status == 200, (status, body)
    return body["ticket"]


def get_session(sid: str) -> dict:
    status, body = call("GET", f"/api/sessions/{sid}")
    assert status == 200, (status, body)
    return body


def concurrent_reports(tid: str, bodies: list[dict]) -> list[tuple[int, dict]]:
    barrier = threading.Barrier(len(bodies))
    out: list[tuple[int, dict] | None] = [None] * len(bodies)

    def worker(i: int, b: dict) -> None:
        barrier.wait(timeout=15)
        out[i] = call("POST", f"/api/tickets/{tid}/report", b, timeout=60)

    threads = [threading.Thread(target=worker, args=(i, b)) for i, b in enumerate(bodies)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(90)
    assert all(t is not None for t in out), "并发请求有未返回者"
    return [t for t in out if t is not None]  # type: ignore[return-value]


def db_path() -> Path | None:
    p = os.environ.get("DB_PATH")
    if not p:
        p = str(ROOT / "data" / "yard.db")
    path = Path(p)
    if not path.is_absolute():
        path = ROOT / path
    return path if path.exists() else None


def db_report_count(tid: str) -> int | None:
    path = db_path()
    if path is None:
        return None
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT COUNT(*) FROM reports WHERE ticket_id=?", (tid,)).fetchone()[0]
    finally:
        con.close()


def scenario_collision(rounds: int = 8) -> None:
    print("\n" + "=" * 78)
    print(f"场景 1：成败相撞（{rounds} 轮真实并发 success/failure）")
    print("=" * 78)
    conflict_seen = 0
    for i in range(rounds):
        s = create_session()
        sid = s["id"]
        tid = claim(sid)["id"]
        results = concurrent_reports(tid, [
            {"result": "success", "report_id": f"live-race-ok-{int(time.time())}-{i}"},
            {"result": "failure", "report_id": f"live-race-no-{int(time.time())}-{i}"},
        ])
        codes = sorted(st for st, _ in results)
        s2 = get_session(sid)
        tnow = next(t for t in s2["tickets"] if t["id"] == tid)
        yard = s2["yard"]
        one_200 = codes.count(200) == 1
        loser = [(st, b) for st, b in results if st != 200]
        loser_code = loser[0][1].get("code") if loser else None
        if loser_code in ("TICKET_REPORT_CONFLICT",):
            conflict_seen += 1
        consistent = (
            (tnow["status"] == "succeeded" and yard["tracks"]["T2"] == ["C01"]
             and yard["lead"][0] == "C02" and s2["confirmed_pulls_total"] == 1)
            or (tnow["status"] == "failed" and yard["tracks"]["T2"] == []
                and yard["lead"][0] == "C01" and s2["confirmed_pulls_total"] == 0)
        )
        rep_n = db_report_count(tid)
        flow_ok = rep_n in (None, 1)
        check(
            f"轮{i+1} 裁决自洽",
            one_200 and bool(loser) and loser_code in
            {"TICKET_REPORT_CONFLICT", "TICKET_NOT_CLAIMED", "REPORT_IN_PROGRESS"} and consistent and flow_ok,
            f"codes={codes} loser={loser_code} ticket={tnow['status']} "
            f"T2={yard['tracks']['T2']} pulls={s2['confirmed_pulls_total']} db_reports={rep_n}",
        )
    print(f"  其中明确收到 TICKET_REPORT_CONFLICT 的轮次：{conflict_seen}/{rounds}")
    check("并发相撞至少出现一次显式冲突裁决", conflict_seen >= 1, f"conflict_seen={conflict_seen}")


def scenario_cross_number() -> None:
    print("\n" + "=" * 78)
    print("场景 2：回报号串号（已占用 report_id 填到别单）")
    print("=" * 78)
    rid = f"live-cross-{int(time.time())}"
    s = create_session()
    sid = s["id"]
    t0 = claim(sid)
    st, r0 = call("POST", f"/api/tickets/{t0['id']}/report",
                  {"result": "success", "report_id": rid})
    check("本单首次占用回报号成功", st == 200 and r0.get("applied") is True, f"status={st}")

    t1 = claim(sid)
    check("领到第二单 seq=1", t1["seq"] == 1, f"seq={t1['seq']}")
    st, err = call("POST", f"/api/tickets/{t1['id']}/report",
                   {"result": "success", "report_id": rid})
    check("别单复用已占用回报号 -> 409 REPORT_ID_CONFLICT",
          st == 409 and err.get("code") == "REPORT_ID_CONFLICT",
          f"status={st} code={err.get('code')}")
    detail = err.get("detail") or {}
    check("冲突明细指向原单",
          (detail.get("occupied_by") or {}).get("ticket_id") == t0["id"]
          and detail.get("requested_ticket_id") == t1["id"],
          json.dumps(detail, ensure_ascii=False)[:200])

    s2 = get_session(sid)
    t1now = next(t for t in s2["tickets"] if t["id"] == t1["id"])
    check("串号被拒后别单仍 claimed、T1 空、牵数=1",
          t1now["status"] == "claimed" and s2["yard"]["tracks"]["T1"] == []
          and s2["confirmed_pulls_total"] == 1,
          f"t1={t1now['status']} T1={s2['yard']['tracks']['T1']} pulls={s2['confirmed_pulls_total']}")
    rep_n = db_report_count(t1["id"])
    check("别单未增写任何流水", rep_n in (None, 0), f"db_reports_for_t1={rep_n}")


def scenario_resend_after_move() -> None:
    print("\n" + "=" * 78)
    print("场景 3：移车后用同一回报号重发本单原结果")
    print("=" * 78)
    rid = f"live-resend-{int(time.time())}"
    s = create_session()
    sid = s["id"]
    t0 = claim(sid)
    st, r0 = call("POST", f"/api/tickets/{t0['id']}/report",
                  {"result": "success", "report_id": rid})
    check("首单成功并记录当时快照 T2=[C01]",
          st == 200 and r0["yard_after"]["tracks"]["T2"] == ["C01"],
          f"yard_after={r0.get('yard_after', {}).get('tracks')}")
    original_report_id = r0["id"]

    t1 = claim(sid)
    st1, _ = call("POST", f"/api/tickets/{t1['id']}/report", {"result": "success"})
    t2 = claim(sid)
    st2, _ = call("POST", f"/api/tickets/{t2['id']}/report", {"result": "success"})
    check("后续两单确认成功", st1 == 200 and st2 == 200, f"statuses={st1},{st2}")
    now = get_session(sid)
    check("当前现场已远离首次办理：T2=[C03,C01]、T1=[C02]、牵数=3",
          now["yard"]["tracks"]["T2"] == ["C03", "C01"]
          and now["yard"]["tracks"]["T1"] == ["C02"]
          and now["confirmed_pulls_total"] == 3,
          f"T2={now['yard']['tracks']['T2']} T1={now['yard']['tracks']['T1']}")

    st, rr = call("POST", f"/api/tickets/{t0['id']}/report",
                  {"result": "success", "report_id": rid})
    ya = rr.get("yard_after") or {}
    check("同号重发 200 且 duplicate=true",
          st == 200 and rr.get("duplicate") is True and rr.get("id") == original_report_id,
          f"status={st} dup={rr.get('duplicate')} id_match={rr.get('id') == original_report_id}")
    check("返回原流水结果 success/applied=true",
          rr.get("result") == "success" and rr.get("applied") is True
          and rr.get("report_id") == rid,
          f"result={rr.get('result')} applied={rr.get('applied')}")
    check("yard_after 是那次办理后的快照（T2=[C01]、T1=[]、道口首车 C02）",
          ya.get("tracks", {}).get("T2") == ["C01"]
          and ya.get("tracks", {}).get("T1") == [] and ya.get("lead", [None])[0] == "C02",
          f"yard_after={json.dumps(ya, ensure_ascii=False)}")
    after = get_session(sid)
    check("重发不重复计数、不增流水",
          after["confirmed_pulls_total"] == 3 and (db_report_count(t0["id"]) in (None, 1)),
          f"pulls={after['confirmed_pulls_total']} db_reports_t0={db_report_count(t0['id'])}")


def scenario_failure_reclaim() -> None:
    print("\n" + "=" * 78)
    print("场景 4：报未成后重领可报新结果，旧失败号重发原结论")
    print("=" * 78)
    old_rid = f"live-fail-old-{int(time.time())}"
    new_rid = f"live-ok-new-{int(time.time())}"
    s = create_session()
    sid = s["id"]
    tid = claim(sid)["id"]
    st, rf = call("POST", f"/api/tickets/{tid}/report",
                  {"result": "failure", "report_id": old_rid, "note": "在线核验失败"})
    check("失败回报 200/applied=false 且车位不变",
          st == 200 and rf["applied"] is False and rf["yard_after"]["tracks"]["T2"] == [],
          f"status={st}")
    rc = call("POST", f"/api/sessions/{sid}/tickets/claim")[1]["ticket"]
    check("重领同一单 attempts=2/status=claimed",
          rc["id"] == tid and rc["attempts"] == 2 and rc["status"] == "claimed",
          f"attempts={rc['attempts']}")
    st, rs = call("POST", f"/api/tickets/{tid}/report",
                  {"result": "success", "report_id": new_rid})
    check("重领后新结果成功入账",
          st == 200 and rs["applied"] is True and rs["yard_after"]["tracks"]["T2"] == ["C01"],
          f"status={st}")
    st, rf2 = call("POST", f"/api/tickets/{tid}/report",
                   {"result": "failure", "report_id": old_rid})
    check("旧失败号重发 -> duplicate 原失败流水与当时车位",
          st == 200 and rf2.get("duplicate") is True and rf2.get("result") == "failure"
          and rf2.get("applied") is False
          and (rf2.get("yard_after") or {}).get("tracks", {}).get("T2") == [],
          f"dup={rf2.get('duplicate')} result={rf2.get('result')}")
    rep_n = db_report_count(tid)
    check("该单真实流水仍为 2 条", rep_n in (None, 2), f"db_reports={rep_n}")


def main() -> int:
    wait_health()
    scenario_collision()
    scenario_cross_number()
    scenario_resend_after_move()
    scenario_failure_reclaim()
    print("\n" + "=" * 78)
    print(f"在线修复核验：{checks_passed} 项通过，{checks_failed} 项失败")
    print("=" * 78)
    if checks_failed:
        print("VERIFY REPORT FIX FAILED ❌")
        return 1
    print("VERIFY REPORT FIX PASSED ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
