"""领域求解器与移动规则的单元测试。"""
from __future__ import annotations

import random

import pytest

from app import domain
from tests.conftest import DEMO_PAYLOAD, UNSOLVABLE_PAYLOAD


def _cfg(p):
    names = tuple(t["name"] for t in p["tracks"])
    caps = tuple(t["capacity"] for t in p["tracks"])
    seal = names.index(p["seal_track"])
    return names, caps, seal


def test_demo_plan_counts_and_validity():
    p = DEMO_PAYLOAD
    names, caps, seal = _cfg(p)
    plan = domain.plan_two_phase(
        domain.initial_state(p["inbound"]), p["unload_order"], caps, names, seal
    )
    assert plan.solvable is True
    assert (plan.pulls_before, plan.pulls_after, plan.pulls_total) == (8, 5, 13)
    assert plan.seal_index == 8
    assert plan.two_track_direct_feasible is False  # 仅用 T1/T2 从初始无法排
    # 检查点：T3 实空，已交 C07/C05
    assert list(plan.checkpoint.tracks[seal]) == []
    assert plan.checkpoint.delivered == ("C07", "C05")
    # 独立模拟整条方案（含封后段）
    domain.verify_full_plan(
        plan, domain.initial_state(p["inbound"]), tuple(p["unload_order"]), caps, seal
    )
    # 封后段绝不触碰待封道
    st = domain.initial_state(p["inbound"])
    seen_seal = False
    for step in plan.steps:
        st = domain.apply_move(st, step.move, tuple(p["unload_order"]), caps)
        if step.phase == "after":
            seen_seal = True
            assert len(st.tracks[seal]) == 0
    assert seen_seal is True
    assert st.delivered == tuple(p["unload_order"])


def test_single_car_can_handover_immediately():
    names, caps, seal = ("T1", "T2", "T3"), (1, 1, 1), 2
    plan = domain.plan_two_phase(domain.initial_state(["A"]), ["A"], caps, names, seal)
    assert plan.solvable
    assert plan.pulls_before == 0          # 待封道初始即空，可直接交检修
    assert plan.pulls_after == 1           # 封后从道口直接交 A
    assert plan.pulls_total == 1
    assert plan.steps[0].phase == "after"


def test_unsolvable_tight_capacity_reverse_order():
    p = UNSOLVABLE_PAYLOAD
    names, caps, seal = _cfg(p)
    plan = domain.plan_two_phase(
        domain.initial_state(p["inbound"]), p["unload_order"], caps, names, seal
    )
    assert plan.solvable is False
    assert plan.three_track_feasible is False
    assert "无解" in (plan.reason or "")


def test_move_validation_rules():
    st = domain.initial_state(["A", "B"])
    order = ("B", "A")
    caps = (1, 1, 1)
    # 非道口端车不能从道口牵
    bad = domain.Move(car="B", src=("lead",), dst=("track", 0))
    with pytest.raises(domain.MoveError):
        domain.apply_move(st, bad, order, caps)
    # 容量满不能再挪入
    full = domain.YardState(lead=(), tracks=(("X",), (), ()), delivered=())
    mv = domain.Move(car="A", src=("lead",), dst=("track", 0))
    with pytest.raises(domain.MoveError):
        domain.apply_move(domain.YardState(lead=("A",), tracks=(("X",), (), ())), mv, ("A",), caps)
    # 不按单交车被拒
    wrong = domain.Move(car="A", src=("lead",), dst=("unload",))
    with pytest.raises(domain.MoveError):
        domain.apply_move(domain.initial_state(["A"]), wrong, ("B",), caps)


def test_stack_lifo_order():
    # 入列 [1,2,3]，要求交 [3,2,1]：三股道容量足够时的走法可验证栈序
    names, caps, seal = ("T1", "T2", "T3"), (3, 3, 3), 2
    plan = domain.plan_two_phase(
        domain.initial_state(["1", "2", "3"]), ["3", "2", "1"], caps, names, seal
    )
    assert plan.solvable
    domain.verify_full_plan(plan, domain.initial_state(["1", "2", "3"]), ("3", "2", "1"), caps, seal)


def test_random_plans_always_simulate():
    rng = random.Random(123)
    for _ in range(60):
        n = rng.randint(1, 7)
        cars = [f"V{i}" for i in range(n)]
        inbound = cars[:]
        rng.shuffle(inbound)
        order = cars[:]
        rng.shuffle(order)
        caps = tuple(rng.randint(0, 3) for _ in range(3))
        seal = rng.randrange(3)
        names = ("A", "B", "C")
        plan = domain.plan_two_phase(
            domain.initial_state(inbound), order, caps, names, seal
        )
        if plan.solvable:
            domain.verify_full_plan(
                plan, domain.initial_state(inbound), tuple(order), caps, seal
            )
            assert plan.pulls_total == len(plan.steps)
            assert plan.pulls_before == sum(1 for s in plan.steps if s.phase == "before")
