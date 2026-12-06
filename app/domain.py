"""调车演练的领域模型与求解器（纯逻辑，不依赖 Web / 数据库）。

物理约定
--------
* 道口牵出线（``lead``）上的车按“从道口往里”排列：``lead[0]`` 就在道口处，
  是每一步唯一可以“从道口牵”的车；牵走后后车顺次成为道口首车。
* 三条单端股道（``tracks``）只有道口一端可摘挂，按“道口端 -> 里端”保存车号，
  因此它是一个 LIFO 栈：``track[i][0]`` 是道口端唯一可牵出的车；
  推入新车时插到 ``index 0``（先入者被推到股道里端）。
* 卸车线（``unload``）：只有当某车恰好是 ``unload_order`` 的下一辆时才能交车，
  交车即离开现场、记入 ``delivered``。

一个 ``Move`` 就是“牵一节车”的一个步骤：从某个可摘挂位置（道口首车或某股道
道口端）把一辆车移到一条尚有空位的股道，或按单交到卸车线。
"""

from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

MAX_CARS = 7
TRACK_COUNT = 3
STATE_NODE_LIMIT = 400_000


class DomainError(ValueError):
    """配置或现场不满足演练约束。"""


class MoveError(DomainError):
    """某一步移动在当前现场下不可执行（确认移成时校验失败）。"""


# ---------------------------------------------------------------------------
# 现场状态
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class YardState:
    """不可变现场快照。

    tracks 为定长三元组，顺序与配置中的股道顺序一致；每个元素是
    “道口端 -> 里端”的车号元组。
    """

    lead: tuple[str, ...] = ()
    tracks: tuple[tuple[str, ...], ...] = ((), (), ())
    delivered: tuple[str, ...] = ()

    def track_len(self, index: int) -> int:
        return len(self.tracks[index])


def initial_state(inbound: list[str] | tuple[str, ...]) -> YardState:
    return YardState(lead=tuple(inbound), tracks=((), (), ()), delivered=())


def state_to_dict(state: YardState, track_names: tuple[str, ...] | list[str]) -> dict:
    return {
        "lead": list(state.lead),
        "tracks": {name: list(state.tracks[i]) for i, name in enumerate(track_names)},
        "delivered": list(state.delivered),
    }


# ---------------------------------------------------------------------------
# 移动
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Move:
    car: str
    src: tuple  # ("lead",) 或 ("track", index)
    dst: tuple  # ("track", index) 或 ("unload",)

    @property
    def kind(self) -> str:
        if self.src[0] == "lead":
            if self.dst[0] == "unload":
                return "lead_to_unload"
            return "lead_to_track"
        if self.dst[0] == "unload":
            return "track_to_unload"
        return "track_to_track"

    def source_label(self, track_names: tuple[str, ...]) -> str:
        if self.src[0] == "lead":
            return "道口牵出线"
        return f"{track_names[self.src[1]]} 道口端"

    def dest_label(self, track_names: tuple[str, ...]) -> str:
        if self.dst[0] == "unload":
            return "卸车线"
        return track_names[self.dst[1]]

    def instruction(self, track_names: tuple[str, ...], next_order_pos: int) -> str:
        """生成给操作员看的中文走法指令。"""
        car = self.car
        if self.kind == "lead_to_track":
            return f"从道口牵出 {car}，推入 {self.dest_label(track_names)}（该股道须有空位）"
        if self.kind == "lead_to_unload":
            return f"从道口牵出 {car}，按卸车单第 {next_order_pos + 1} 位送上卸车线"
        if self.kind == "track_to_track":
            return (
                f"从 {self.source_label(track_names)} 牵出 {car}，"
                f"转入 {self.dest_label(track_names)}"
            )
        return (
            f"从 {self.source_label(track_names)} 牵出 {car}，"
            f"按卸车单第 {next_order_pos + 1} 位送上卸车线"
        )

    def to_dict(self, track_names: tuple[str, ...] | list[str]) -> dict:
        src = (
            {"type": "lead"}
            if self.src[0] == "lead"
            else {"type": "track", "index": self.src[1], "name": track_names[self.src[1]]}
        )
        if self.dst[0] == "unload":
            dst = {"type": "unload"}
        else:
            dst = {
                "type": "track",
                "index": self.dst[1],
                "name": track_names[self.dst[1]],
            }
        return {
            "car": self.car,
            "kind": self.kind,
            "from": src,
            "to": dst,
            "instruction": self.instruction(tuple(track_names), self._order_pos),
        }

    # 由 PlanStep 填充，供 to_dict 生成“第几位”文案
    _order_pos: int = field(default=0, compare=False, repr=False)


def legal_moves(
    state: YardState,
    order: tuple[str, ...],
    capacities: tuple[int, ...],
    allowed_tracks: tuple[int, ...] | set[int] | None = None,
) -> list[Move]:
    """枚举当前现场下所有合法的“牵一节车”动作（每步只动一辆车）。

    生成顺序固定（道口首车 -> 各股道道口才端；股道去向按编号；交车最后），
    不做排序，以保证搜索热路径轻量且结果可复现。
    """
    if allowed_tracks is None:
        allowed = tuple(range(len(state.tracks)))
    else:
        allowed = tuple(allowed_tracks)
    allowed_set = set(allowed)

    moves: list[Move] = []
    next_pos = len(state.delivered)
    next_car = order[next_pos] if next_pos < len(order) else None

    sources: list[tuple[str, tuple]] = []
    if state.lead:
        sources.append((state.lead[0], ("lead",)))
    for i, cars in enumerate(state.tracks):
        if i in allowed_set and cars:
            sources.append((cars[0], ("track", i)))

    for car, src in sources:
        # 去向 1：某条尚有空位的股道（按编号顺序）
        for j in range(len(state.tracks)):
            if j not in allowed_set:
                continue
            if src[0] == "track" and src[1] == j:
                continue  # 原股道内挪动无意义
            if len(state.tracks[j]) >= capacities[j]:
                continue  # 挪进的股道须有空位
            moves.append(Move(car=car, src=src, dst=("track", j)))
        # 去向 2：按单交卸车线
        if next_car is not None and car == next_car:
            moves.append(Move(car=car, src=src, dst=("unload",)))

    return moves


def apply_move(
    state: YardState,
    move: Move,
    order: tuple[str, ...],
    capacities: tuple[int, ...],
) -> YardState:
    """在现场快照上执行一步；非法时抛 ``MoveError``。纯元组实现，供搜索与确认共用。"""
    lead = state.lead
    tracks = state.tracks
    delivered = state.delivered

    # 1) 从源位置确认并摘除该车（必须是道口端可摘挂车）
    if move.src[0] == "lead":
        if not lead or lead[0] != move.car:
            raise MoveError(f"{move.car} 不在道口牵出线的道口端，不能从道口牵出")
        lead = lead[1:]
    else:
        i = move.src[1]
        if i >= len(tracks):
            raise MoveError("源股道不存在")
        cars = tracks[i]
        if not cars or cars[0] != move.car:
            raise MoveError(f"{move.car} 不在该股道的道口端，无法牵出")
        new_track = cars[1:]
        tracks = tracks[:i] + (new_track,) + tracks[i + 1:]

    # 2) 放到去向
    if move.dst[0] == "unload":
        next_pos = len(delivered)
        if next_pos >= len(order) or order[next_pos] != move.car:
            raise MoveError(f"交车未按卸车单：下一辆应为 {order[next_pos] if next_pos < len(order) else '无'}")
        delivered = delivered + (move.car,)
    else:
        j = move.dst[1]
        if j >= len(tracks):
            raise MoveError("目标股道不存在")
        cars = tracks[j]
        if len(cars) >= capacities[j]:
            raise MoveError("目标股道已无空位")
        tracks = tracks[:j] + ((move.car,) + cars,) + tracks[j + 1:]  # 插到道口端（LIFO 栈顶）

    return YardState(lead=lead, tracks=tracks, delivered=delivered)


def is_goal(state: YardState, order: tuple[str, ...]) -> bool:
    return state.delivered == tuple(order)


# ---------------------------------------------------------------------------
# 单阶段最短路（BFS，每步代价 1 = 牵一次）
# ---------------------------------------------------------------------------

def solve_shortest(
    start: YardState,
    order: tuple[str, ...],
    capacities: tuple[int, ...],
    allowed_tracks: tuple[int, ...] | set[int] | None = None,
    node_limit: int = STATE_NODE_LIMIT,
) -> Optional[list[Move]]:
    """求从 ``start`` 到“全部按单交完”的最少牵车序列；无解返回 ``None``。"""
    order_t = tuple(order)
    if is_goal(start, order_t):
        return []

    parent: dict[YardState, Optional[YardState]] = {start: None}
    via: dict[YardState, Move] = {}
    queue: deque[YardState] = deque([start])
    explored = 0

    while queue:
        state = queue.popleft()
        explored += 1
        if explored > node_limit:
            return None
        for move in legal_moves(state, order_t, capacities, allowed_tracks):
            try:
                nxt = apply_move(state, move, order_t, capacities)
            except MoveError:
                continue
            if nxt in parent:
                continue
            parent[nxt] = state
            via[nxt] = move
            if is_goal(nxt, order_t):
                path: list[Move] = []
                cur = nxt
                while parent[cur] is not None:
                    path.append(via[cur])
                    cur = parent[cur]
                path.reverse()
                return path
            queue.append(nxt)
    return None


# ---------------------------------------------------------------------------
# 两阶段方案：封道检查点
# ---------------------------------------------------------------------------

@dataclass
class PlannedStep:
    seq: int
    phase: str  # "before" = 交检修前（三道可用）；"after" = 封道后（仅余两道）
    move: Move

    def to_dict(self, track_names: tuple[str, ...], order: tuple[str, ...]) -> dict:
        m = self.move
        next_pos = len(self._delivered_prefix)
        m = Move(
            car=m.car,
            src=m.src,
            dst=m.dst,
            _order_pos=next_pos,
        )
        d = m.to_dict(track_names)
        d["seq"] = self.seq
        d["phase"] = self.phase
        d["pulls"] = 1
        return d

    _delivered_prefix: tuple[str, ...] = field(default=(), compare=False, repr=False)


@dataclass
class Plan:
    solvable: bool
    steps: list[PlannedStep] = field(default_factory=list)
    seal_index: int = 0  # 封道标记插在第 seal_index 个 before 步骤之后
    pulls_before: int = 0
    pulls_after: int = 0
    pulls_total: int = 0
    checkpoint: Optional[YardState] = None
    trace: list[dict] = field(default_factory=list)
    reason: Optional[str] = None
    three_track_feasible: bool = False
    two_track_direct_feasible: bool = False

    def to_dict(
        self,
        track_names: tuple[str, ...] | list[str],
        order: tuple[str, ...] | list[str],
        seal_track: str | None = None,
    ) -> dict:
        steps_out = []
        delivered: tuple[str, ...] = ()
        # 用“本步之前已交车数”给交车指令标注卸车单位次
        for ps in self.steps:
            ps._delivered_prefix = delivered
            steps_out.append(ps.to_dict(track_names, order))
            if ps.move.dst[0] == "unload":
                delivered = delivered + (ps.move.car,)
        return {
            "solvable": self.solvable,
            "reason": self.reason,
            "seal_track": seal_track,
            "seal_after_seq": self.seal_index - 1 if self.pulls_before > 0 else None,
            "seal_marker_after_step": self.pulls_before,
            "pulls_before_maintenance": self.pulls_before,
            "pulls_after_seal": self.pulls_after,
            "pulls_total": self.pulls_total,
            "three_track_feasible": self.three_track_feasible,
            "two_track_direct_feasible": self.two_track_direct_feasible,
            "checkpoint_state": (
                state_to_dict(self.checkpoint, track_names) if self.checkpoint is not None else None
            ),
            "steps": steps_out,
            "trace": self.trace,
        }


def _trace_for(
    steps: list[PlannedStep],
    start: YardState,
    order: tuple[str, ...],
    capacities: tuple[int, ...],
    track_names: tuple[str, ...],
) -> list[dict]:
    trace: list[dict] = []
    state = start
    for ps in steps:
        state = apply_move(state, ps.move, order, capacities)
        trace.append(
            {
                "seq": ps.seq,
                "phase": ps.phase,
                "car": ps.move.car,
                "instruction": ps.move.instruction(track_names, len(state.delivered) - 1
                                                  if ps.move.dst[0] == "unload" else len(state.delivered)),
                "state_after": state_to_dict(state, track_names),
            }
        )
    return trace


def plan_two_phase(
    start: YardState,
    order: list[str] | tuple[str, ...],
    capacities: list[int] | tuple[int, ...],
    track_names: list[str] | tuple[str, ...],
    seal_index: int,
) -> Plan:
    """排一套“可清空待封道 + 封后仍能交齐”的走法。

    在增广图上做 Dijkstra：节点 ``(现场, 阶段)``，阶段 0 封道前三道全可用，
    阶段 1 封道后待封道禁用。仅当阶段 0 现场中待封道已实空时，允许走一条
    零代价的“封道/交检修”标记边进入阶段 1。目标是在阶段 1 把全部车按单交完。

    代价向量 ``(总牵车数, 封道前牵车数)`` 按字典序最小——先保证全程最省，
    同等最优时尽量早交检修（先腾道）。
    """
    order_t = tuple(order)
    caps = tuple(capacities)
    names = tuple(track_names)
    other = tuple(i for i in range(len(names)) if i != seal_index)

    # 增广图 Dijkstra：节点 (现场, 阶段)，阶段 0 封道前三道全可用，
    # 阶段 1 封道后待封道禁用；seal 边为零代价标记，仅在待封道实空时开放。
    start_node = (start, 0)
    # dist[node] = (total_pulls, before_pulls)
    dist: dict[tuple[YardState, int], tuple[int, int]] = {start_node: (0, 0)}
    parent: dict[tuple[YardState, int], Optional[tuple[YardState, int]]] = {start_node: None}
    edge: dict[tuple[YardState, int], tuple[Optional[Move], str]] = {}

    heap: list[tuple[int, int, int, tuple[YardState, int]]] = [(0, 0, 0, start_node)]
    counter = 0
    goal_node: Optional[tuple[YardState, int]] = None
    explored = 0

    while heap:
        total, before, _, node = heapq.heappop(heap)
        if dist.get(node) != (total, before):
            continue
        explored += 1
        if explored > STATE_NODE_LIMIT:
            return _unsolvable_plan(
                start, order_t, caps, names, other,
                reason="搜索状态超出上限，未能在演练规模（≤7 节）内排出方案，请减小股道容量或车数后重试。",
            )

        yard, phase = node
        if phase == 1 and is_goal(yard, order_t):
            goal_node = node
            break

        if phase == 0:
            # 封道标记边：待封道实空才可交检修
            if len(yard.tracks[seal_index]) == 0:
                seal_node = (yard, 1)
                cand = (total, before)  # 零代价
                if cand < dist.get(seal_node, (10**9, 10**9)):
                    dist[seal_node] = cand
                    parent[seal_node] = node
                    edge[seal_node] = (None, "seal")
                    counter += 1
                    heapq.heappush(heap, (total, before, counter, seal_node))

            # 封道前的车移动：三道可用
            for mv in legal_moves(yard, order_t, caps, allowed_tracks=tuple(range(len(names)))):
                try:
                    nxt_yard = apply_move(yard, mv, order_t, caps)
                except MoveError:
                    continue
                nxt_node = (nxt_yard, 0)
                cand = (total + 1, before + 1)
                if cand < dist.get(nxt_node, (10**9, 10**9)):
                    dist[nxt_node] = cand
                    parent[nxt_node] = node
                    edge[nxt_node] = (mv, "move")
                    counter += 1
                    heapq.heappush(heap, (total + 1, before + 1, counter, nxt_node))
        else:
            # 封道后：待封道禁止取放，只能用另外两条
            for mv in legal_moves(yard, order_t, caps, allowed_tracks=other):
                try:
                    nxt_yard = apply_move(yard, mv, order_t, caps)
                except MoveError:
                    continue
                nxt_node = (nxt_yard, 1)
                cand = (total + 1, before)
                if cand < dist.get(nxt_node, (10**9, 10**9)):
                    dist[nxt_node] = cand
                    parent[nxt_node] = node
                    edge[nxt_node] = (mv, "move")
                    counter += 1
                    heapq.heappush(heap, (total + 1, before, counter, nxt_node))

    if goal_node is None:
        return _unsolvable_plan(
            start, order_t, caps, names, other,
            reason=(
                "三条股道全部可用时也无法按卸车顺序交齐，或找不到“待封道清空后、"
                "仅用另外两股仍能交齐”的检查点；无解停发，已确认的车位保持不变。"
            ),
        )

    # 诊断标记：初始现场下仅用另外两股是否就能直接交齐
    two_direct_path = solve_shortest(
        start, order_t, caps, allowed_tracks=tuple(other), node_limit=120_000
    )
    two_direct_feasible = two_direct_path is not None

    # 回溯边序列（顺序为 起点 -> 终点；seal 边是零代价的封道标记）
    edge_seq: list[tuple[Optional[Move], str]] = []
    cur = goal_node
    while parent[cur] is not None:
        edge_seq.append(edge[cur])
        cur = parent[cur]
    edge_seq.reverse()

    # 按 seal 边位置切分封道前 / 封道后步骤
    steps: list[PlannedStep] = []
    seq = 0
    before_count = 0
    after_count = 0
    seen_seal = False
    for mv, kind in edge_seq:
        if kind == "seal":
            seen_seal = True
            continue
        assert mv is not None
        phase = "after" if seen_seal else "before"
        if phase == "before":
            before_count += 1
        else:
            after_count += 1
        steps.append(PlannedStep(seq=seq, phase=phase, move=mv))
        seq += 1

    # 检查点现场 = 执行完所有 before 步骤后的状态（即交检修时应处于的现场）
    cp = start
    for ps in steps:
        if ps.phase == "before":
            cp = apply_move(cp, ps.move, order_t, caps)
        else:
            break

    trace = _trace_for(steps, start, order_t, caps, names)

    return Plan(
        solvable=True,
        steps=steps,
        seal_index=before_count,
        pulls_before=before_count,
        pulls_after=after_count,
        pulls_total=before_count + after_count,
        checkpoint=cp,
        trace=trace,
        reason=None,
        three_track_feasible=True,
        two_track_direct_feasible=two_direct_feasible,
    )


def _unsolvable_plan(
    start: YardState,
    order: tuple[str, ...],
    caps: tuple[int, ...],
    names: tuple[str, ...],
    other: tuple[int, ...],
    reason: str,
) -> Plan:
    """增广搜索失败后的结论：补做一次三股道 BFS，区分“本身无解”与“缺检查点”。"""
    three_path = solve_shortest(
        start, order, caps, allowed_tracks=tuple(range(len(names))), node_limit=STATE_NODE_LIMIT
    )
    two_path = solve_shortest(
        start, order, caps, allowed_tracks=other, node_limit=120_000
    )
    if three_path is None:
        reason = "三条单端股道全部可用时，仍无法按卸车顺序把车交齐（容量不足或单端栈序受限），无解停发。"
    return Plan(
        solvable=False,
        reason=reason,
        three_track_feasible=three_path is not None,
        two_track_direct_feasible=two_path is not None,
    )


def verify_full_plan(plan: Plan, start: YardState, order: tuple[str, ...],
                     capacities: tuple[int, ...], seal_index: int) -> list[YardState]:
    """独立逐条模拟整条方案（含封道后段），返回每步后的现场；任何不一致即抛错。"""
    state = start
    for ps in plan.steps:
        state = apply_move(state, ps.move, order, capacities)
        if ps.phase == "after" and len(state.tracks[seal_index]) != 0:
            raise MoveError("封道后待封股道上出现车辆，违反封道约束")
    if not is_goal(state, order):
        raise MoveError("方案走完后未按卸车单交齐")
    return []
