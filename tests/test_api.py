"""Flask API 端到端测试：挂单、拒单试算、成交、撤单、上限重算与约束。"""

import pytest

from app import create_app
from app.server import MAX_ACTIVE_ORDERS, MAX_LOTS_PER_ORDER


@pytest.fixture()
def client():
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


def post(client, url, payload=None):
    return client.post(url, json=payload or {})


def setup(client, cash=2000, near=2, far=-1):
    resp = post(client, "/api/setup", {"cash": cash, "near_position": near, "far_position": far})
    assert resp.status_code == 200
    return resp.get_json()


def test_initial_state(client):
    data = client.get("/api/state").get_json()
    assert data["cash"] == 2000
    assert data["near_position"] == 2
    assert data["far_position"] == -1
    # 220 = 100*3 - 80
    assert data["current_margin"] == 220
    assert data["max_margin"] == 220
    assert data["orders"] == []


def test_place_single_order_and_worst_case(client):
    setup(client)
    # 近月买 3 手：全成交 => 近月 +5 远月 -1，600-80=520
    resp = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 3,
    })
    assert resp.status_code == 200
    snap = resp.get_json()["snapshot"]
    order = snap["orders"][0]
    assert order["remaining"] == 3 and order["status"] == "active"
    assert snap["max_margin"] == 520
    assert snap["worst_fills"][0]["fill_lots"] == 3
    assert snap["worst_meta"]["combinations"] == 2


def test_spread_order_legs(client):
    setup(client, cash=5000, near=0, far=0)
    resp = post(client, "/api/orders", {
        "kind": "spread", "direction": "buy", "lots": 4,
    })
    snap = resp.get_json()["snapshot"]
    # 全成交 => +4 / -4 => 800 - 320 = 480
    assert snap["max_margin"] == 480
    order = snap["orders"][0]
    assert "近月" in order["legs_text"] and "远月" in order["legs_text"]


def test_reject_order_when_over_cash_keeps_state_unchanged(client):
    setup(client, cash=300, near=0, far=0)
    before = client.get("/api/state").get_json()
    # 近月买 10 手 => 上限 1000 > 300，应拒单
    resp = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 10,
    })
    assert resp.status_code == 422
    body = resp.get_json()
    trial = body["trial"]
    assert trial["accepted"] is False
    assert trial["projected_max_margin"] == 1000
    assert trial["shortfall"] == 700
    assert any(f["is_candidate"] for f in trial["fills"])

    after = client.get("/api/state").get_json()
    # 原持仓和挂单照旧
    assert after["orders"] == before["orders"]
    assert after["near_position"] == before["near_position"] == 0
    assert after["far_position"] == before["far_position"] == 0
    assert after["cash"] == before["cash"] == 300
    # 拒单事件写入日志
    assert any("拒单" in line for line in after["logs"])


def test_trial_does_not_mutate_state(client):
    setup(client, cash=300, near=0, far=0)
    before = client.get("/api/state").get_json()
    resp = post(client, "/api/orders/trial", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 10,
    })
    assert resp.status_code == 200
    trial = resp.get_json()["trial"]
    assert trial["accepted"] is False
    after = client.get("/api/state").get_json()
    assert after["orders"] == before["orders"]
    assert after["max_margin"] == before["max_margin"] == 0


def test_trial_accepted_preview(client):
    setup(client, cash=5000)
    resp = post(client, "/api/orders/trial", {
        "kind": "spread", "direction": "buy", "lots": 2,
    })
    trial = resp.get_json()["trial"]
    assert trial["accepted"] is True
    assert trial["shortfall"] == 0


def test_fill_single_updates_position_and_remaining(client):
    setup(client)
    oid = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 3,
    }).get_json()["snapshot"]["orders"][0]["id"]

    resp = post(client, f"/api/orders/{oid}/fill", {"lots": 2})
    snap = resp.get_json()
    assert snap["near_position"] == 4   # 2 + 2
    assert snap["far_position"] == -1
    order = snap["orders"][0]
    assert order["filled"] == 2 and order["remaining"] == 1
    assert order["status"] == "active"
    # 上限随剩余手数重算：再成交 1 手 => 5/-1 => 520
    assert snap["max_margin"] == 520

    # 余下 1 手成交后单据置为 filled
    snap = post(client, f"/api/orders/{oid}/fill", {"lots": 1}).get_json()
    assert snap["orders"][0]["status"] == "filled"
    assert snap["orders"][0]["remaining"] == 0
    assert snap["near_position"] == 5
    # 无活动挂单，上限回到当前保证金
    assert snap["max_margin"] == snap["current_margin"] == 520


def test_spread_fill_is_synchronized(client):
    setup(client, cash=5000, near=0, far=0)
    oid = post(client, "/api/orders", {
        "kind": "spread", "direction": "buy", "lots": 5,
    }).get_json()["snapshot"]["orders"][0]["id"]

    snap = post(client, f"/api/orders/{oid}/fill", {"lots": 3}).get_json()
    assert snap["near_position"] == 3
    assert snap["far_position"] == -3
    order = snap["orders"][0]
    assert order["filled"] == 3 and order["remaining"] == 2


def test_fill_validation(client):
    setup(client)
    oid = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 2,
    }).get_json()["snapshot"]["orders"][0]["id"]

    # 超过剩余手数
    resp = post(client, f"/api/orders/{oid}/fill", {"lots": 3})
    assert resp.status_code == 400
    # 零或负数
    assert post(client, f"/api/orders/{oid}/fill", {"lots": 0}).status_code == 400
    # 已成交完的单据不可再成交
    post(client, f"/api/orders/{oid}/fill", {"lots": 2})
    resp = post(client, f"/api/orders/{oid}/fill", {"lots": 1})
    assert resp.status_code == 400


def test_cancel_only_removes_unfilled_part(client):
    setup(client)
    oid = post(client, "/api/orders", {
        "kind": "single", "leg": "far", "direction": "sell", "lots": 4,
    }).get_json()["snapshot"]["orders"][0]["id"]
    # 先成交 1 手
    snap = post(client, f"/api/orders/{oid}/fill", {"lots": 1}).get_json()
    assert snap["far_position"] == -2  # -1 - 1

    # 撤余单：只撤剩余 3 手，已成交保留
    snap = post(client, f"/api/orders/{oid}/cancel").get_json()
    order = snap["orders"][0]
    assert order["status"] == "cancelled"
    assert order["filled"] == 1
    assert order["remaining"] == 0
    assert snap["far_position"] == -2
    # 撤单后重算：无活动挂单，上限 = 当前保证金；当前 2 / -2 => 400-160=240
    assert snap["max_margin"] == 240
    assert snap["current_margin"] == 240

    # 已撤单据不能再撤/再成交
    assert post(client, f"/api/orders/{oid}/cancel").status_code == 400
    assert post(client, f"/api/orders/{oid}/fill", {"lots": 1}).status_code == 400


def test_order_constraints(client):
    setup(client, cash=10_000_000, near=0, far=0)

    # 单笔超过 10 手
    resp = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": MAX_LOTS_PER_ORDER + 1,
    })
    assert resp.status_code == 400

    # 非法类型 / 方向 / 缺腿
    assert post(client, "/api/orders", {"kind": "futures", "direction": "buy", "lots": 1}).status_code == 400
    assert post(client, "/api/orders", {"kind": "single", "direction": "buy", "lots": 1}).status_code == 400
    assert post(client, "/api/orders", {"kind": "spread", "direction": "hold", "lots": 1}).status_code == 400
    # 浮点与字符串数字的严格校验
    assert post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 1.5,
    }).status_code == 400

    # 挂满 12 笔后第 13 笔被拒
    for i in range(MAX_ACTIVE_ORDERS):
        ok = post(client, "/api/orders", {
            "kind": "single", "leg": "near", "direction": "buy", "lots": 1,
        })
        assert ok.status_code == 200
    overflow = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 1,
    })
    assert overflow.status_code == 400
    assert "上限" in overflow.get_json()["error"]

    # 成交一笔释放名额后可再挂
    first_id = client.get("/api/state").get_json()["orders"][0]["id"]
    post(client, f"/api/orders/{first_id}/fill", {"lots": 1})
    again = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 1,
    })
    assert again.status_code == 200


def test_setup_validation_and_reset(client):
    # 负资金不允许
    resp = post(client, "/api/setup", {"cash": -1, "near_position": 0, "far_position": 0})
    assert resp.status_code == 400
    # 非整数
    resp = post(client, "/api/setup", {"cash": 1.5, "near_position": 0, "far_position": 0})
    assert resp.status_code == 400

    snap = setup(client, cash=100, near=-3, far=3)
    assert snap["cash"] == 100
    assert snap["near_position"] == -3 and snap["far_position"] == 3
    # -3/+3 完全配对：600 - 240 = 360，期初已超资金 -> 页面可见缺口
    assert snap["current_margin"] == 360
    assert snap["headroom"] == 100 - 360


def test_reset_sets_limit_to_opening_cash(client):
    """重置演练后以期初资金作为保证金限额。"""
    setup(client, cash=5000, near=0, far=0)
    snap = client.get("/api/state").get_json()
    assert snap["margin_limit"] == 5000

    # 调整到更低限额后再重置，限额回到新的期初资金
    post(client, "/api/limit", {"limit": 300})
    assert client.get("/api/state").get_json()["margin_limit"] == 300
    snap = setup(client, cash=1200, near=0, far=0)
    assert snap["margin_limit"] == 1200


# ---- 风控保证金限额调整 --------------------------------------------------

def _place(client, kind, direction, lots, leg=None):
    payload = {"kind": kind, "direction": direction, "lots": lots}
    if leg:
        payload["leg"] = leg
    resp = post(client, "/api/orders", payload)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["snapshot"]["orders"][-1]["id"]


def test_limit_preview_does_not_mutate_state(client):
    setup(client, cash=5000, near=0, far=0)
    _place(client, "single", "buy", 5, leg="near")   # 最坏 500
    _place(client, "single", "buy", 3, leg="far")    # 最坏 300
    before = client.get("/api/state").get_json()

    resp = post(client, "/api/limit/trial", {"limit": 400})
    assert resp.status_code == 200
    plan = resp.get_json()["plan"]
    assert plan["feasible"] is True
    # 期初空仓，限额 400：只留远月买 3 手（300）或只留近月买 5 手（500 不行），
    # 因此须撤近月 5 手，撤 5 手；或撤远月 3 手后近月 5 手仍 500 > 400，不可行。
    assert plan["cancelled_lots"] == 5
    assert [r["remaining"] for r in plan["cancelled"]] == [5]
    assert plan["max_margin"] == 300

    after = client.get("/api/state").get_json()
    assert after["margin_limit"] == before["margin_limit"] == 5000
    assert after["orders"] == before["orders"]


def test_limit_apply_cancels_whole_remainder_and_updates_limit(client):
    setup(client, cash=5000, near=0, far=0)
    near_id = _place(client, "single", "buy", 5, leg="near")
    far_id = _place(client, "single", "buy", 1, leg="far")
    # 先部分成交近月买单 2 手：剩余 3 手，已成交 2 手保留
    snap = post(client, f"/api/orders/{near_id}/fill", {"lots": 2}).get_json()
    assert snap["near_position"] == 2

    plan = post(client, "/api/limit/trial", {"limit": 300}).get_json()["plan"]
    assert plan["feasible"] is True
    resp = post(client, "/api/limit", {
        "limit": 300,
        "book_token": plan["book_token"],
        "plan_id": plan["plan_id"],
        "cancel_order_ids": [r["order_id"] for r in plan["cancelled"]],
    })
    assert resp.status_code == 200
    body = resp.get_json()
    snap = body["snapshot"]
    assert snap["margin_limit"] == 300
    # 近月已成交 2 手 + 剩余 3 手（最多到 5 手 => 500）、远月 1 手（300）：
    # 只留近月单超限、只留远月单 300 可行，故整笔撤销近月剩余 3 手。
    assert body["cancelled_count"] == 1
    assert body["cancelled_lots"] == 3
    orders = {o["id"]: o for o in snap["orders"]}
    assert orders[near_id]["status"] == "cancelled"
    assert orders[near_id]["filled"] == 2 and orders[near_id]["remaining"] == 0
    assert orders[near_id]["cancel_reason"] == "limit"
    assert orders[far_id]["status"] == "active"
    # 撤单与限额同时生效：新账面的最高保证金 300 <= 限额 300
    assert snap["max_margin"] == 300
    assert snap["limit_headroom"] == 0
    assert snap["near_position"] == 2 and snap["far_position"] == 0
    assert any("风控撤单" in line for line in snap["logs"])


def test_limit_apply_rejected_when_position_alone_exceeds(client):
    setup(client, cash=5000, near=3, far=-3)  # 600 - 240 = 360
    _place(client, "single", "buy", 1, leg="near")
    before = client.get("/api/state").get_json()

    resp = post(client, "/api/limit", {"limit": 300})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["stale"] is False
    assert body["plan"]["feasible"] is False
    assert body["plan"]["shortfall"] == 60

    after = client.get("/api/state").get_json()
    assert after["margin_limit"] == before["margin_limit"] == 5000
    assert after["orders"] == before["orders"]
    assert any("拒绝限额调整" in line for line in after["logs"])


def test_limit_apply_rejects_stale_plan_after_fill(client):
    """求解期间可报成交；提交时账面已变，旧方案不能撤单或改限额。"""
    setup(client, cash=5000, near=0, far=0)
    near_id = _place(client, "single", "buy", 5, leg="near")
    _place(client, "single", "buy", 3, leg="far")

    plan = post(client, "/api/limit/trial", {"limit": 300}).get_json()["plan"]
    assert plan["feasible"] is True
    old_ids = [r["order_id"] for r in plan["cancelled"]]
    old_token = plan["book_token"]
    old_limit = client.get("/api/state").get_json()["margin_limit"]

    # 求解期间成交 1 手，账面变化
    resp = post(client, f"/api/orders/{near_id}/fill", {"lots": 1})
    assert resp.status_code == 200

    resp = post(client, "/api/limit", {
        "limit": 300, "book_token": old_token, "cancel_order_ids": old_ids,
    })
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["stale"] is True
    assert body["book_token"] != old_token

    after = client.get("/api/state").get_json()
    # 旧方案没有撤单、没有改限额
    assert after["margin_limit"] == old_limit
    assert {o["id"]: o["status"] for o in after["orders"]}[near_id] == "active"
    assert after["near_position"] == 1

    # 按新账面重算后可正常生效
    fresh = post(client, "/api/limit/trial", {"limit": 300}).get_json()["plan"]
    assert fresh["book_token"] == after["book_token"]
    resp = post(client, "/api/limit", {
        "limit": 300,
        "book_token": fresh["book_token"],
        "cancel_order_ids": [r["order_id"] for r in fresh["cancelled"]],
    })
    assert resp.status_code == 200
    snap = resp.get_json()["snapshot"]
    assert snap["margin_limit"] == 300
    assert snap["max_margin"] <= 300


def test_limit_apply_without_token_always_recomputes_on_current_book(client):
    """旧方案即使不带 token，也不能按旧账撤单：服务端按提交时账面重算。"""
    setup(client, cash=5000, near=0, far=0)
    near_id = _place(client, "single", "buy", 5, leg="near")
    far_id = _place(client, "single", "buy", 3, leg="far")
    stale_ids = [
        r["order_id"]
        for r in post(client, "/api/limit/trial", {"limit": 300}).get_json()["plan"]["cancelled"]
    ]
    assert stale_ids == [near_id]

    post(client, f"/api/orders/{near_id}/fill", {"lots": 4})  # 账面变化：近月 4 手

    # 不提交 token / cancel_order_ids：服务端按当前账面重算并生效。
    # 当前 4/0，近月剩余 1 手；限额 500 时保留近月单、撤销远月 3 手。
    resp = post(client, "/api/limit", {"limit": 500})
    assert resp.status_code == 200
    body = resp.get_json()
    snap = body["snapshot"]
    orders = {o["id"]: o for o in snap["orders"]}
    assert snap["margin_limit"] == 500
    assert snap["max_margin"] == 500
    assert orders[far_id]["status"] == "cancelled"
    assert orders[near_id]["status"] == "active"
    assert body["cancelled_lots"] == 3

    # 用旧方案的单据集合提交：与当前账面最优方案不一致，按旧方案拒绝
    resp = post(client, "/api/limit", {
        "limit": 450, "cancel_order_ids": [far_id],
    })
    assert resp.status_code == 409
    assert resp.get_json()["stale"] is True
    after = client.get("/api/state").get_json()
    assert after["margin_limit"] == 500  # 旧方案没有改限额
    assert {o["id"]: o["status"] for o in after["orders"]}[near_id] == "active"


def test_orders_and_trials_use_new_limit_after_apply(client):
    """新限额生效后，试挂与挂单均按新限额判断。"""
    setup(client, cash=5000, near=0, far=0)
    _place(client, "single", "buy", 5, leg="near")
    resp = post(client, "/api/limit", {"limit": 400})
    assert resp.status_code == 200
    snap = resp.get_json()["snapshot"]
    assert snap["margin_limit"] == 400
    assert snap["max_margin"] == 0  # 近月 5 手被整笔撤掉

    # 试挂远月买 4 手：上限 400 <= 400，通过
    trial = post(client, "/api/orders/trial", {
        "kind": "single", "leg": "far", "direction": "buy", "lots": 4,
    }).get_json()["trial"]
    assert trial["accepted"] is True
    assert trial["margin_limit"] == 400

    # 试挂远月买 5 手：上限 500 > 400，按新限额拒绝（虽然 500 <= 资金 5000）
    resp = post(client, "/api/orders", {
        "kind": "single", "leg": "far", "direction": "buy", "lots": 5,
    })
    assert resp.status_code == 422
    body = resp.get_json()
    assert body["trial"]["projected_max_margin"] == 500
    assert body["trial"]["shortfall"] == 100

    # 挂 4 手可通过，且挂单上限按限额判断
    resp = post(client, "/api/orders", {
        "kind": "single", "leg": "far", "direction": "buy", "lots": 4,
    })
    assert resp.status_code == 200
    assert resp.get_json()["snapshot"]["max_margin"] == 400


def test_limit_fill_interleaving_keeps_margin_within_limit(client):
    """调额与成交交错：每次成功调整后，保留委托无论怎样成交都不超新限额。"""
    setup(client, cash=20_000, near=1, far=0)
    _place(client, "spread", "buy", 8)
    _place(client, "single", "buy", 6, leg="near")
    _place(client, "single", "sell", 4, leg="far")

    resp = post(client, "/api/limit", {"limit": 900})
    assert resp.status_code == 200
    snap = resp.get_json()["snapshot"]
    assert snap["max_margin"] <= 900

    # 对每个仍活动的单据登记成交，每次成交后最高保证金仍须 <= 限额
    for order in snap["orders"]:
        if order["status"] != "active":
            continue
        remaining = order["remaining"]
        if remaining <= 0:
            continue
        resp = post(client, f"/api/orders/{order['id']}/fill", {"lots": remaining})
        assert resp.status_code == 200
        cur = resp.get_json()
        assert cur["max_margin"] <= cur["margin_limit"] <= 900
        assert cur["current_margin"] <= cur["margin_limit"]



def test_index_page_renders(client):
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "期货跨期保证金演练" in html
    assert "app.js" in html
    assert "风控保证金限额调整" in html
    assert "limit-value" in html and "btn-limit-apply" in html


def test_limit_preview_and_apply_edge_cases(client):
    setup(client, cash=1000, near=1, far=-1)  # 当前保证金 200-80=120
    # 无活动挂单：方案可行且无需撤单
    plan = post(client, "/api/limit/trial", {"limit": 500}).get_json()["plan"]
    assert plan["feasible"] is True
    assert plan["cancelled"] == [] and plan["cancelled_lots"] == 0
    assert plan["max_margin"] == 120
    assert plan["current_limit"] == 1000

    # 提高限额也允许
    resp = post(client, "/api/limit", {"limit": 2000})
    assert resp.status_code == 200
    assert resp.get_json()["snapshot"]["margin_limit"] == 2000

    # 非法限额
    assert post(client, "/api/limit/trial", {"limit": -1}).status_code == 400
    assert post(client, "/api/limit/trial", {}).status_code == 400
    assert post(client, "/api/limit", {"limit": 1.5}).status_code == 400
    # 限额在 2000 元，非法请求不得改动
    assert client.get("/api/state").get_json()["margin_limit"] == 2000

    # 手动撤单不带风控原因标记
    oid = _place(client, "single", "buy", 1, leg="near")
    snap = post(client, f"/api/orders/{oid}/cancel").get_json()
    assert snap["orders"][-1]["cancel_reason"] is None


def test_limit_token_invalidated_by_previous_limit_change(client):
    setup(client, cash=5000, near=0, far=0)
    _place(client, "single", "buy", 5, leg="near")
    _place(client, "single", "buy", 3, leg="far")

    plan = post(client, "/api/limit/trial", {"limit": 800}).get_json()["plan"]
    assert plan["cancelled"] == []  # 最坏 800 <= 800，无需撤单
    assert post(client, "/api/limit", {"limit": 800}).status_code == 200
    # 限额已变，同一 token 再提交必须按旧方案拒绝
    resp = post(client, "/api/limit", {
        "limit": 800,
        "book_token": plan["book_token"],
        "cancel_order_ids": [r["order_id"] for r in plan["cancelled"]],
    })
    assert resp.status_code == 409
    assert resp.get_json()["stale"] is True


def test_limit_token_invalidated_by_reset(client):
    """重置演练也算账面变化：重置前的方案不能在新期初上撤单或改限额。"""
    setup(client, cash=5000, near=0, far=0)
    _place(client, "single", "buy", 5, leg="near")
    plan = post(client, "/api/limit/trial", {"limit": 300}).get_json()["plan"]
    assert plan["cancelled"] != []

    reset_snap = setup(client, cash=5000, near=0, far=0)  # 同样参数的干净重置
    resp = post(client, "/api/limit", {
        "limit": 300,
        "book_token": plan["book_token"],
        "cancel_order_ids": [r["order_id"] for r in plan["cancelled"]],
    })
    assert resp.status_code == 409
    assert resp.get_json()["stale"] is True
    after = client.get("/api/state").get_json()
    assert after["margin_limit"] == reset_snap["margin_limit"] == 5000
    assert after["orders"] == []


def test_limit_plan_after_cancel_of_active_order_invalidates_token(client):
    setup(client, cash=5000, near=0, far=0)
    _place(client, "single", "buy", 5, leg="near")
    other = _place(client, "single", "buy", 3, leg="far")
    plan = post(client, "/api/limit/trial", {"limit": 500}).get_json()["plan"]
    assert plan["cancelled"] != []

    # 求解期间手工撤掉另一张单，旧方案同样失效
    post(client, f"/api/orders/{other}/cancel")
    resp = post(client, "/api/limit", {
        "limit": 500, "book_token": plan["book_token"],
    })
    assert resp.status_code == 409
    assert resp.get_json()["stale"] is True
    assert client.get("/api/state").get_json()["margin_limit"] == 5000


def test_full_workflow_invariant_margin_never_exceeds_cash_after_accept(client):
    """被接受的挂单，其任何部分成交后当前保证金都不应超过当时资金（上限约束的推论）。"""
    setup(client, cash=800, near=1, far=0)

    # 挂两张单：跨期买 2 手、近月卖 3 手
    r1 = post(client, "/api/orders", {"kind": "spread", "direction": "buy", "lots": 2})
    assert r1.status_code == 200
    r2 = post(client, "/api/orders", {"kind": "single", "leg": "near", "direction": "sell", "lots": 3})
    assert r2.status_code == 200
    ids = [o["id"] for o in client.get("/api/state").get_json()["orders"]]

    # 随意顺序、部分数量成交，每步检查资金约束
    post(client, f"/api/orders/{ids[0]}/fill", {"lots": 2})
    snap = client.get("/api/state").get_json()
    assert snap["current_margin"] <= snap["cash"]

    post(client, f"/api/orders/{ids[1]}/fill", {"lots": 1})
    snap = client.get("/api/state").get_json()
    assert snap["current_margin"] <= snap["cash"]

    post(client, f"/api/orders/{ids[1]}/fill", {"lots": 2})
    snap = client.get("/api/state").get_json()
    assert snap["current_margin"] <= snap["cash"]
    assert snap["max_margin"] == snap["current_margin"]
