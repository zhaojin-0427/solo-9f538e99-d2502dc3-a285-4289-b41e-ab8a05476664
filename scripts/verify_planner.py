#!/usr/bin/env python3
"""求解器离线自检：打印内置示例走法与计数，并对随机场景做独立模拟校验。

用法：python3 scripts/verify_planner.py
退出码 0 表示全部校验通过。
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import domain  # noqa: E402

DEMO = {
    "names": ("T1", "T2", "T3"),
    "caps": (3, 2, 2),
    "inbound": ["C01", "C02", "C03", "C04", "C05", "C06", "C07"],
    "order": ["C07", "C05", "C03", "C01", "C06", "C04", "C02"],
    "seal": 2,  # T3
}


def main() -> int:
    print("=" * 72)
    print("内置示例：7 车 / 容量 T1=3 T2=2 T3=2 / 待封 T3")
    print("车列(道口->里):", " ".join(DEMO["inbound"]))
    print("卸车顺序      :", " ".join(DEMO["order"]))
    print("=" * 72)

    start = domain.initial_state(DEMO["inbound"])
    plan = domain.plan_two_phase(start, DEMO["order"], DEMO["caps"], DEMO["names"], DEMO["seal"])
    if not plan.solvable:
        print("示例竟然无解：", plan.reason)
        return 1

    delivered = 0
    for step in plan.steps:
        mark = "封前" if step.phase == "before" else "封后"
        order_pos = delivered if step.move.dst[0] == "unload" else delivered
        text = step.move.instruction(DEMO["names"], order_pos)
        if step.move.dst[0] == "unload":
            delivered += 1
        print(f"{step.seq + 1:>2} [{mark}] {text}")

    print("-" * 72)
    print(f"交检修前牵车：{plan.pulls_before} 次")
    print(f"封道后续交  ：{plan.pulls_after} 次")
    print(f"全程牵车    ：{plan.pulls_total} 次")
    print(f"仅用 T1/T2 从初始可直接交齐：{plan.two_track_direct_feasible}")
    print(f"检查点待封 T3 车位：{list(plan.checkpoint.tracks[DEMO['seal']])}")

    domain.verify_full_plan(plan, start, tuple(DEMO["order"]), DEMO["caps"], DEMO["seal"])
    print("✓ 整条方案（含封后段）独立模拟通过：待封道保持空、最终按单交齐")

    # 无解样例
    bad_in = [f"C{i:02d}" for i in range(1, 8)]
    bad_order = list(reversed(bad_in))
    bad = domain.plan_two_phase(domain.initial_state(bad_in), bad_order, (1, 1, 1),
                                DEMO["names"], DEMO["seal"])
    assert not bad.solvable
    print("✓ 无解样例（容量全 1 + 反序交车）正确判为无解：", bad.reason)

    # 随机回归
    rng = random.Random(20261205)
    for _ in range(100):
        n = rng.randint(1, 7)
        cars = [f"R{i}" for i in range(n)]
        inbound = cars[:]
        rng.shuffle(inbound)
        order = cars[:]
        rng.shuffle(order)
        caps = tuple(rng.randint(0, 3) for _ in range(3))
        seal = rng.randrange(3)
        p = domain.plan_two_phase(domain.initial_state(inbound), order, caps,
                                  ("A", "B", "C"), seal)
        if p.solvable:
            domain.verify_full_plan(p, domain.initial_state(inbound), tuple(order), caps, seal)
    print("✓ 100 个随机场景方案全部通过独立模拟校验")
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
