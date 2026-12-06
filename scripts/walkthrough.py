#!/usr/bin/env python3
"""对正在运行的服务做端到端演练（纯标准库 HTTP 客户端）。

前置：先启动服务，例如
    DB_PATH=/workspace/data/yard.db python3 -m uvicorn app.main:app --port 8000
然后：
    python3 scripts/walkthrough.py [BASE_URL]

脚本会真实走一遍：建场排产 -> 首单失败/重领/幂等重报 -> 逐单确认 ->
三闸交检修 -> 封后禁取放 -> 无解停发 -> 核对 SQLite 落库。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8000")


def call(method: str, path: str, body=None, expect: int | None = None):
    url = BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        status = e.code
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {"raw": raw}
    if expect is not None and status != expect:
        raise AssertionError(f"{method} {path} 期望 {expect}，实际 {status}: {payload}")
    return status, payload


def wait_health(timeout: float = 30) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            status, body = call("GET", "/health")
            if status == 200 and body.get("status") == "ok":
                print(f"[ok] 服务健康：{BASE}/health")
                return
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.5)
    raise RuntimeError(f"服务未就绪：{last}")


def main() -> int:
    wait_health()

    print("\n" + "=" * 78)
    print("1) 载入内置示例并建场排产  POST /api/demo/seed")
    print("=" * 78)
    _, s = call("POST", "/api/demo/seed", expect=200)
    sid = s["id"]
    p = s["plan"]
    print(f"会话 {sid}  阶段={s['phase']}  待封={s['seal_track']}")
    print(f"计数：交检修前 {p['pulls_before_maintenance']} 牵 | 封后 {p['pulls_after_seal']} 牵 | "
          f"全程 {p['pulls_total']} 牵")
    print(f"仅用另外两股从初始可直交：{p['two_track_direct_feasible']}")
    print("走法：")
    for st in p["steps"]:
        tag = "封前" if st["phase"] == "before" else "封后"
        print(f"  {st['seq'] + 1:>2} [{tag}] {st['instruction']}")

    print("\n" + "=" * 78)
    print("2) 交检修前先尝试封道（应被 GATE_OPEN_TICKETS 拦截）")
    print("=" * 78)
    status, err = call("POST", f"/api/sessions/{sid}/handover", expect=409)
    print(f"[ok] {status} {err['code']}：{err['message']}")

    print("\n" + "=" * 78)
    print("3) 首单：领单 -> 报移未成 -> 车位不变 -> 重领同单 -> 移成 -> 幂等重报")
    print("=" * 78)
    _, claim = call("POST", f"/api/sessions/{sid}/tickets/claim", expect=200)
    t0 = claim["ticket"]
    tid = t0["id"]
    print(f"领第 {t0['seq'] + 1} 单：{t0['step']['instruction']}")
    _, rf = call("POST", f"/api/tickets/{tid}/report",
                 {"result": "failure", "note": "walkthrough 模拟道岔未到位"}, expect=200)
    print(f"报失败：applied={rf['applied']} 单据状态={rf['ticket']['status']}")
    _, s_now = call("GET", f"/api/sessions/{sid}")
    print(f"失败后现场：道口首车={s_now['yard']['lead'][0]}，T2={s_now['yard']['tracks']['T2']}（应仍为空）")
    assert s_now["yard"]["lead"][0] == "C01" and s_now["yard"]["tracks"]["T2"] == []

    _, claim2 = call("POST", f"/api/sessions/{sid}/tickets/claim", expect=200)
    assert claim2["ticket"]["id"] == tid and claim2["ticket"]["attempts"] == 2
    print(f"重领同一单：attempts={claim2['ticket']['attempts']}（从原位续排）")

    _, rs = call("POST", f"/api/tickets/{tid}/report",
                 {"result": "success", "report_id": "walkthrough-rep-0001"}, expect=200)
    print(f"报成功：applied={rs['applied']} duplicate={rs['duplicate']}")
    _, dup = call("POST", f"/api/tickets/{tid}/report",
                  {"result": "success", "report_id": "walkthrough-rep-0001"}, expect=200)
    print(f"同 report_id 重报：duplicate={dup['duplicate']} applied={dup['applied']}（重报不重记）")
    _, dup2 = call("POST", f"/api/tickets/{tid}/report", {"result": "success"}, expect=200)
    print(f"已完成单再次回报：duplicate={dup2['duplicate']}")

    print("\n" + "=" * 78)
    print("4) 依次领完交检修前其余单据并确认移成")
    print("=" * 78)
    n = 1  # 首单已确认
    while True:
        status, r = call("POST", f"/api/sessions/{sid}/tickets/claim")
        if status == 409 and r.get("code") == "BEFORE_PHASE_COMPLETE":
            print(f"[ok] {r['message']}")
            break
        assert status == 200, r
        t = r["ticket"]
        _, rr = call("POST", f"/api/tickets/{t['id']}/report", {"result": "success"}, expect=200)
        assert rr["applied"] is True
        n += 1
        y = rr["yard_after"]
        print(f"  第 {t['seq'] + 1:>2} 单确认：{t['step']['car']}；"
              f"T3={y['tracks']['T3']} 已交={y['delivered']}")
    _, s_final = call("GET", f"/api/sessions/{sid}")
    print(f"交检修前共确认 {s_final['confirmed_pulls_before']} 牵；"
          f"待封 T3 实空={s_final['yard']['tracks']['T3'] == []}；已交={s_final['yard']['delivered']}")
    assert s_final["confirmed_pulls_before"] == p["pulls_before_maintenance"] == 8
    assert s_final["yard"]["tracks"]["T3"] == []

    print("\n" + "=" * 78)
    print("5) 三闸通过，交检修封道")
    print("=" * 78)
    _, h = call("POST", f"/api/sessions/{sid}/handover", expect=200)
    for name, g in h["handover"]["gates"].items():
        print(f"  闸门 {name}: pass={g['pass']} " + json.dumps({k: v for k, v in g.items() if k != 'pass'}, ensure_ascii=False))
    print(f"[ok] 交检修完成：{h['handover']['seal_track']}；封后仍需 {h['post_seal_plan']['pulls_after_seal']} 牵交齐")
    print("封后续作：")
    for st in h["post_seal_plan"]["steps"]:
        print(f"  {st['seq'] + 1:>2} {st['instruction']}")

    print("\n" + "=" * 78)
    print("6) 封道后禁止取放（领单/回报/重复封道均 409）")
    print("=" * 78)
    _, e1 = call("POST", f"/api/sessions/{sid}/tickets/claim", expect=409)
    print(f"[ok] 封后领单 -> {e1['code']}")
    after_tid = [t for t in s_final["tickets"] if t["phase"] == "after"][0]["id"]
    _, e2 = call("POST", f"/api/tickets/{after_tid}/report", {"result": "success"}, expect=409)
    print(f"[ok] 封后回报 -> {e2['code']}")
    _, e3 = call("POST", f"/api/sessions/{sid}/handover", expect=409)
    print(f"[ok] 重复交检修 -> {e3['code']}")

    print("\n" + "=" * 78)
    print("7) 无解场景：容量全 1、7 车反序交 -> 无解停发、不发单、保留车位")
    print("=" * 78)
    bad = {
        "title": "walkthrough-无解",
        "tracks": [{"name": "T1", "capacity": 1}, {"name": "T2", "capacity": 1},
                   {"name": "T3", "capacity": 1}],
        "inbound": [f"C{i:02d}" for i in range(1, 8)],
        "unload_order": [f"C{i:02d}" for i in range(7, 0, -1)],
        "seal_track": "T3",
    }
    _, bs = call("POST", "/api/sessions", body=bad, expect=201)
    print(f"phase={bs['phase']} tickets={len(bs['tickets'])}")
    print(f"reason={bs['plan']['reason']}")
    _, e4 = call("POST", f"/api/sessions/{bs['id']}/tickets/claim", expect=409)
    print(f"[ok] 无解会话领单 -> {e4['code']}")

    print("\n" + "=" * 78)
    print("8) SQLite 落库核对")
    print("=" * 78)
    db_path = Path(os.environ.get("DB_PATH", str(ROOT / "data" / "yard.db")))
    if not db_path.is_absolute():
        db_path = ROOT / db_path
    if db_path.exists():
        con = sqlite3.connect(db_path)
        cur = con.cursor()
        for table in ["sessions", "plan_revisions", "yard_state", "tickets", "reports", "audit_events"]:
            cnt = cur.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            print(f"  表 {table:<14} {cnt} 行")
        con.close()
        print(f"[ok] SQLite 现场/单据库：{db_path}")
    else:
        print(f"[skip] 未找到 {db_path}（若服务在容器内，库在卷 /data/yard.db）")

    print("\nWALKTHROUGH PASSED ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
