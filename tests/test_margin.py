"""保证金引擎单元测试：公式、跨期配对、上限枚举与暴力枚举交叉验证。"""

import itertools
import random

import pytest

from app import margin


def make_order(near_delta, far_delta, remaining):
    return {
        "near_delta": near_delta,
        "far_delta": far_delta,
        "remaining": remaining,
    }


def test_margin_formula_basic():
    # 只有近月 3 手：3 * 100
    assert margin.margin_requirement(3, 0) == 300
    # 近月 +2、远月 -1：100*3 - 80*1 = 220
    assert margin.margin_requirement(2, -1) == 220
    # 近月 -2、远月 +1：同样 220
    assert margin.margin_requirement(-2, 1) == 220
    # 完全配对的反向持仓：+3 / -3 -> 600 - 240 = 360
    assert margin.margin_requirement(3, -3) == 360
    # 同向不配对：+3 / +2 -> 500
    assert margin.margin_requirement(3, 2) == 500
    # 空仓为 0
    assert margin.margin_requirement(0, 0) == 0


def test_spread_pairs():
    assert margin.spread_pairs(3, -2) == 2
    assert margin.spread_pairs(-3, 2) == 2
    assert margin.spread_pairs(3, 2) == 0
    assert margin.spread_pairs(0, -2) == 0
    assert margin.spread_pairs(2, 0) == 0


def test_deltas():
    # 跨期单：买 -> 近月 +1 远月 -1；卖 -> 近月 -1 远月 +1
    assert margin.order_delta("spread", "buy") == (1, -1)
    assert margin.order_delta("spread", "sell") == (-1, 1)
    # 单腿单
    assert margin.single_leg_delta("near", "buy") == (1, 0)
    assert margin.single_leg_delta("near", "sell") == (-1, 0)
    assert margin.single_leg_delta("far", "buy") == (0, 1)
    assert margin.single_leg_delta("far", "sell") == (0, -1)
    with pytest.raises(ValueError):
        margin.order_delta("single", "buy")


def test_worst_case_no_orders_equals_current():
    worst = margin.worst_case(2, -1, [])
    assert worst["max_margin"] == 220
    assert worst["fills"] == []
    assert worst["combinations"] == 1


def test_worst_case_single_leg_order():
    # 期初空仓，挂一张近月买单 3 手：不成交 0 元，全成交 300 元 -> 上限 300
    orders = [make_order(1, 0, 3)]
    worst = margin.worst_case(0, 0, orders)
    assert worst["max_margin"] == 300
    assert worst["fills"] == [3]
    assert worst["near_position"] == 3


def test_worst_case_spread_order():
    # 空仓 + 跨期买 4 手：全成交 => 近月 +4 远月 -4，800 - 320 = 480
    orders = [make_order(1, -1, 4)]
    worst = margin.worst_case(0, 0, orders)
    assert worst["max_margin"] == 480
    assert worst["fills"] == [4]
    assert worst["pairs"] == 4


def test_worst_case_mixed_scenario_manual():
    # 期初近月 +2、远月 -1（保证金 220）
    # 单 A：近月卖 2 手（delta -1, 0），全成交后 0/-1 => 100
    # 单 B：远月买 3 手（0, +1），全成交后 2/2  => 400（同向无配对）
    # A+B 全成交：0/2 => 200；只成交 B：2/2 => 400 为最高
    orders = [make_order(-1, 0, 2), make_order(0, 1, 3)]
    worst = margin.worst_case(2, -1, orders)
    assert worst["max_margin"] == 400
    assert worst["fills"] == [0, 3]
    assert (worst["near_position"], worst["far_position"]) == (2, 2)


def test_worst_case_vertex_matches_bruteforce_random():
    """大量随机小场景：顶点枚举的最大值必须等于逐手全枚举的最大值。"""
    rng = random.Random(20261127)
    deltas = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, -1), (-1, 1)]
    for scenario in range(300):
        n = rng.randint(0, 4)
        orders = []
        for _ in range(n):
            d = rng.choice(deltas)
            orders.append(make_order(d[0], d[1], rng.randint(1, 4)))
        near0 = rng.randint(-4, 4)
        far0 = rng.randint(-4, 4)

        vertex = margin.worst_case(near0, far0, orders)
        brute = margin.worst_case_bruteforce(near0, far0, orders)
        assert vertex["max_margin"] == brute["max_margin"], (
            f"场景 {scenario} 不一致: orders={orders}, near0={near0}, far0={far0}"
        )
        # 顶点解给出的成交手数必须合法且确实达到该保证金
        assert len(vertex["fills"]) == n
        for qty, order in zip(vertex["fills"], orders):
            assert qty in (0, order["remaining"])
        near, far = margin.apply_fills(near0, far0, orders, vertex["fills"])
        assert margin.margin_requirement(near, far) == vertex["max_margin"]


def test_bruteforce_enumerates_every_combination():
    orders = [make_order(1, 0, 2), make_order(0, 1, 3)]
    brute = margin.worst_case_bruteforce(0, 0, orders)
    # (2+1) * (3+1) = 12 种
    assert brute["combinations"] == 12


def test_full_grid_max_is_at_vertex_exhaustive():
    """对一个固定小场景，直接枚举整格点并验证最大值仅在顶点出现/被顶点取到。"""
    orders = [make_order(1, -1, 3), make_order(-1, 0, 2)]
    near0, far0 = 1, -1
    values = {}
    for q1, q2 in itertools.product(range(4), range(3)):
        near, far = margin.apply_fills(near0, far0, orders, [q1, q2])
        values[(q1, q2)] = margin.margin_requirement(near, far)
    grid_max = max(values.values())
    vertex = margin.worst_case(near0, far0, orders)
    assert vertex["max_margin"] == grid_max
    # 顶点（每维取 0 或上限）中的最大值即整格最大值
    vertex_values = [values[(q1, q2)] for q1 in (0, 3) for q2 in (0, 2)]
    assert max(vertex_values) == grid_max


def test_max_12_orders_enumeration_size_and_speed():
    """12 笔挂单时组合数 4096，且计算在毫秒级完成。"""
    import time

    orders = [make_order(1, -1, 10) for _ in range(12)]
    start = time.perf_counter()
    worst = margin.worst_case(0, 0, orders)
    elapsed = time.perf_counter() - start
    assert worst["combinations"] == 4096
    assert elapsed < 0.5
    # 12 张跨期买 10 手全成交 => +120 / -120 => 24000 - 9600 = 14400
    assert worst["max_margin"] == 14400
    assert worst["fills"] == [10] * 12


# ---- 限额调整撤单方案 ----------------------------------------------------

def plan_bruteforce(near0, far0, orders, limit):
    """直接对每个保留子集做逐手全枚举，求最少撤销手数的最优方案。"""
    n = len(orders)
    total = sum(o["remaining"] for o in orders)
    best = None
    for mask in range(1 << n):
        kept = [orders[i] for i in range(n) if (mask >> i) & 1]
        worst = margin.worst_case_bruteforce(near0, far0, kept)
        if worst["max_margin"] > limit:
            continue
        cancelled_lots = total - sum(o["remaining"] for o in kept)
        key = (cancelled_lots, n - len(kept))
        if best is None or key < best[0]:
            best = (key, mask, worst["max_margin"])
    return best


def test_plan_cancellation_infeasible_when_position_exceeds_limit():
    plan = margin.plan_cancellation(2, -1, [], 100)
    assert plan["feasible"] is False
    assert plan["current_margin"] == 220
    assert plan["shortfall"] == 120
    assert plan["cancelled_indices"] == []


def test_plan_cancellation_no_orders_needed():
    plan = margin.plan_cancellation(2, -1, [], 220)
    assert plan["feasible"] is True
    assert plan["cancelled_indices"] == []
    assert plan["max_margin"] == 220
    assert plan["cancelled_lots"] == 0


def test_plan_cancellation_minimises_cancelled_lots():
    # 期初 0/0，两张单：近月买 5 手（500）与近月卖 4 手（-400）。
    # 若全保留，最坏是近月 +5 => 500。限额设 400 时必须撤掉买 5 手；
    # 撤卖 4 手不够（最坏仍是 500），因此最优撤 5 手。
    orders = [make_order(1, 0, 5), make_order(-1, 0, 4)]
    plan = margin.plan_cancellation(0, 0, orders, 400)
    assert plan["feasible"] is True
    assert plan["cancelled_lots"] == 5
    assert plan["cancelled_indices"] == [0]
    assert plan["max_margin"] == 400
    assert plan["retained_indices"] == [1]

    # 限额 400 时撤掉卖 4 手也可行吗？不行：买 5 全成交 => 500 > 400
    plan2 = margin.plan_cancellation(0, 0, orders, 500)
    assert plan2["cancelled_indices"] == []
    assert plan2["cancelled_lots"] == 0
    assert plan2["max_margin"] == 500


def test_plan_cancellation_keeps_cheapest_hedges():
    # 期初 0/0，跨期买 6 手（+6/-6）与近月买 2 手。两张都全成交 => +8/-6，
    # 保证金 1400-480=920；只留跨期单 => 720；只留近月买单 => 200。
    orders = [make_order(1, -1, 6), make_order(1, 0, 2)]
    # 限额 800：撤掉 2 手的近月买单即可（剩跨期单最坏 720），
    # 比撤 6 手跨期单更省手数。
    plan = margin.plan_cancellation(0, 0, orders, 800)
    assert plan["cancelled_indices"] == [1]
    assert plan["cancelled_lots"] == 2
    assert plan["max_margin"] == 720

    # 限额 700：仅撤 2 手不够（跨期单最坏 720 > 700），须撤 6 手跨期单；
    # 剩近月买单最坏 200。
    plan = margin.plan_cancellation(0, 0, orders, 700)
    assert plan["feasible"] is True
    assert plan["cancelled_lots"] == 6
    assert plan["cancelled_indices"] == [0]
    assert plan["max_margin"] == 200


def test_plan_cancellation_fills_attain_max_margin():
    orders = [make_order(1, 0, 3), make_order(0, -1, 2)]
    plan = margin.plan_cancellation(1, 0, orders, 1000)
    assert plan["feasible"] is True
    assert plan["cancelled_indices"] == []
    near, far = margin.apply_fills(1, 0, orders, plan["fills"])
    assert (near, far) == (plan["near_position"], plan["far_position"])
    assert margin.margin_requirement(near, far) == plan["max_margin"]


def test_plan_cancellation_obeys_spread_discount():
    # 期初 0/0，跨期卖 4 手（-4/+4）：全成交 800-320=480，与成交手数无关地
    # 线性（每手净增 20），故限额 480 时无需撤单。
    orders = [make_order(-1, 1, 4)]
    plan = margin.plan_cancellation(0, 0, orders, 480)
    assert plan["cancelled_indices"] == []
    assert plan["max_margin"] == 480
    # 限额 479 时连跨期单都不能留，只能撤 4 手。
    plan = margin.plan_cancellation(0, 0, orders, 479)
    assert plan["cancelled_indices"] == [0]
    assert plan["cancelled_lots"] == 4
    assert plan["max_margin"] == 0


def test_plan_cancellation_matches_bruteforce_random():
    """随机场景：保留集合的最坏保证金与逐手全枚举一致，且撤销手数最少。"""
    rng = random.Random(20261128)
    deltas = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, -1), (-1, 1)]
    for scenario in range(200):
        n = rng.randint(0, 4)
        orders = [make_order(*rng.choice(deltas), rng.randint(1, 4)) for _ in range(n)]
        near0 = rng.randint(-4, 4)
        far0 = rng.randint(-4, 4)
        current = margin.margin_requirement(near0, far0)
        worst_all = margin.worst_case(near0, far0, orders)["max_margin"]
        # 在 [current, worst_all] 内随机取值，含两端
        limit = rng.randint(current, max(current, worst_all))

        plan = margin.plan_cancellation(near0, far0, orders, limit)
        assert plan["feasible"] is True
        kept = [orders[i] for i in plan["retained_indices"]]
        worst = margin.worst_case(near0, far0, kept)["max_margin"]
        assert worst == plan["max_margin"]
        assert worst <= limit

        expected = plan_bruteforce(near0, far0, orders, limit)
        assert plan["cancelled_lots"] == expected[0][0], (
            f"场景 {scenario} 撤销手数非最少: plan={plan}, expected={expected}"
        )
        # 撤销手数相同时，允许不同的平手方案（例如少撤单据 vs 少留单据），
        # 只要求方案本身可行且达成其声称的最高保证金。
        kept_fills = [plan["fills"][i] for i in plan["retained_indices"]]
        near, far = margin.apply_fills(near0, far0, kept, kept_fills)
        assert margin.margin_requirement(near, far) == plan["max_margin"]


def test_plan_cancellation_full_12_orders_speed_and_optimum():
    """12 笔单据时 2^12 子集 / SOS DP 毫秒级完成，且撤销量严格最少。"""
    import time

    # 12 张近月买单各 10 手，期初空仓：保证金随成交单调增，全保留 => 12000。
    # 限额 5000 时，最多保留 5 张（5000），其余 7 张（70 手）必须撤。
    orders = [make_order(1, 0, 10) for _ in range(12)]
    start = time.perf_counter()
    plan = margin.plan_cancellation(0, 0, orders, 5000)
    elapsed = time.perf_counter() - start
    assert elapsed < 0.5
    assert plan["feasible"] is True
    assert plan["cancelled_lots"] == 70
    assert plan["max_margin"] == 5000
    assert plan["combinations"] == 4096
    assert plan["retained_combinations"] == 1 << 5

