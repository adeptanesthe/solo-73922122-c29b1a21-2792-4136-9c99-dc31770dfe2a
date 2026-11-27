"""期货跨期保证金演练 —— Flask 应用。

单进程内存状态（带线程锁），重启或调用 /api/reset 即恢复默认演示场景。
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from typing import Any

from flask import Flask, jsonify, render_template, request

from . import margin

MAX_ACTIVE_ORDERS = 12          # 最多同时挂 12 笔
MAX_LOTS_PER_ORDER = 10         # 每笔至多 10 手
MAX_LOG_ENTRIES = 80
CANCEL_REASON_LIMIT = "limit"   # 风控限额调整触发的整笔撤余量

DEFAULT_STATE = {
    "cash": 2000,               # 账户资金（元）
    "near_position": 2,         # 期初近月净持仓（手，带方向）
    "far_position": -1,         # 期初远月净持仓（手，带方向）
}


class ApiError(Exception):
    """携带 HTTP 状态码的业务校验错误。"""

    def __init__(self, message: str, status: int = 400, extra: dict | None = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra or {}


def _new_state() -> dict[str, Any]:
    return {
        "cash": DEFAULT_STATE["cash"],
        "margin_limit": DEFAULT_STATE["cash"],  # 风控保证金限额，重置时等于期初资金
        "near_position": DEFAULT_STATE["near_position"],
        "far_position": DEFAULT_STATE["far_position"],
        "orders": [],          # 全部单据（含已成交/已撤），新单 append 到末尾
        "logs": [],
        "order_seq": 0,
        "book_version": 0,     # 持仓 / 活动委托 / 限额任一变化即递增
    }


class OrderStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.state = _new_state()
        self._generation = 0   # 跨重置单调递增，避免重置后旧方案"复活"

    # ---- 通用工具 -------------------------------------------------------
    def _log(self, text: str) -> None:
        self.state["logs"].append(text)
        if len(self.state["logs"]) > MAX_LOG_ENTRIES:
            del self.state["logs"][: -MAX_LOG_ENTRIES]

    def _bump_book(self) -> None:
        """标记账面（持仓 / 活动委托 / 限额）已变化。"""
        self.state["book_version"] += 1

    def _active_orders(self) -> list[dict]:
        return [o for o in self.state["orders"] if o["status"] == "active"]

    def _get_order(self, order_id: str) -> dict:
        for order in self.state["orders"]:
            if order["id"] == order_id:
                return order
        raise ApiError(f"找不到单据 {order_id}", 404)

    def _book_token(self) -> str:
        """账面校验标记：持仓、活动委托、当前限额或任一写操作变化都会改变它。

        预览出的撤单方案只能用于生成它时的同一账面；提交时若不一致，
        服务端会拒绝旧方案并按新账面重算。
        """
        active = self._active_orders()
        payload = {
            "generation": self._generation,
            "version": self.state["book_version"],
            "cash": self.state["cash"],
            "margin_limit": self.state["margin_limit"],
            "near_position": self.state["near_position"],
            "far_position": self.state["far_position"],
            "active": [
                [o["id"], o["remaining"], o["near_delta"], o["far_delta"]]
                for o in active
            ],
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return f"g{self._generation}v{self.state['book_version']}-{digest[:16]}"

    def _recalc(self, extra_orders: list[dict] | None = None) -> dict:
        """以当前持仓 + 活动挂单（可附加一张试算单）重算上限。"""
        active = self._active_orders()
        orders = active + (extra_orders or [])
        worst = margin.worst_case(
            self.state["near_position"], self.state["far_position"], orders
        )
        current = margin.margin_requirement(
            self.state["near_position"], self.state["far_position"]
        )
        return {
            "current_margin": current,
            "max_margin": worst["max_margin"],
            "fills": worst["fills"],
            "near_position": worst["near_position"],
            "far_position": worst["far_position"],
            "pairs": worst["pairs"],
            "combinations": worst["combinations"],
            "order_ids": [o["id"] for o in orders],
        }

    # ---- 公开操作 -------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            calc = self._recalc()
            cash = self.state["cash"]
            limit = self.state["margin_limit"]
            return {
                "cash": cash,
                "margin_limit": limit,
                "near_position": self.state["near_position"],
                "far_position": self.state["far_position"],
                "current_margin": calc["current_margin"],
                "max_margin": calc["max_margin"],
                "headroom": cash - calc["max_margin"],
                "limit_headroom": limit - calc["max_margin"],
                "worst_fills": self._format_worst(calc),
                "worst_meta": {
                    "combinations": calc["combinations"],
                    "pairs": calc["pairs"],
                    "near_position": calc["near_position"],
                    "far_position": calc["far_position"],
                },
                "limits": {
                    "max_active_orders": MAX_ACTIVE_ORDERS,
                    "max_lots_per_order": MAX_LOTS_PER_ORDER,
                },
                "book_version": self.state["book_version"],
                "book_token": self._book_token(),
                "orders": [self._public_order(o) for o in self.state["orders"]],
                "logs": list(self.state["logs"]),
            }

    def _format_worst(self, calc: dict) -> list[dict]:
        rows = []
        for order_id, qty in zip(calc["order_ids"], calc["fills"]):
            order = next(o for o in self.state["orders"] if o["id"] == order_id)
            if qty <= 0:
                continue
            rows.append(
                {
                    "order_id": order_id,
                    "seq": order["seq"],
                    "kind": order["kind"],
                    "leg": order["leg"],
                    "direction": order["direction"],
                    "fill_lots": qty,
                    "remaining": order["remaining"],
                    "legs_text": order["legs_text"],
                }
            )
        return rows

    @staticmethod
    def _public_order(order: dict) -> dict:
        return {
            "id": order["id"],
            "seq": order["seq"],
            "kind": order["kind"],
            "leg": order["leg"],
            "direction": order["direction"],
            "lots": order["lots"],
            "filled": order["filled"],
            "remaining": order["remaining"],
            "status": order["status"],
            "legs_text": order["legs_text"],
            "cancel_reason": order.get("cancel_reason"),
        }

    @staticmethod
    def _build_limit_plan(
        near: int,
        far: int,
        active: list[dict],
        limit: int,
        current_limit: int,
        book_token: str,
    ) -> dict:
        """按给定账面快照为新限额求解撤单方案（纯计算，不写状态）。"""
        plan = margin.plan_cancellation(near, far, active, limit)
        return {
            "plan_id": uuid.uuid4().hex[:12],
            "book_token": book_token,
            "current_limit": current_limit,
            "feasible": plan["feasible"],
            "limit": limit,
            "current_margin": plan["current_margin"],
            "max_margin": plan["max_margin"],
            "limit_headroom": (
                limit - plan["max_margin"] if plan["feasible"] else None
            ),
            "shortfall": plan["shortfall"],
            "cancelled_lots": plan["cancelled_lots"],
            "cancelled_count": plan["cancelled_count"],
            "cancelled": [
                {
                    "order_id": active[i]["id"],
                    "seq": active[i]["seq"],
                    "kind": active[i]["kind"],
                    "leg": active[i]["leg"],
                    "direction": active[i]["direction"],
                    "legs_text": active[i]["legs_text"],
                    "remaining": active[i]["remaining"],
                    "filled": active[i]["filled"],
                }
                for i in plan["cancelled_indices"]
            ],
            "retained": [
                {
                    "order_id": active[i]["id"],
                    "seq": active[i]["seq"],
                    "legs_text": active[i]["legs_text"],
                    "remaining": active[i]["remaining"],
                    "fill_lots": plan["fills"][i],
                }
                for i in plan["retained_indices"]
            ],
            "retained_combinations": plan["retained_combinations"],
            "combinations": plan["combinations"],
            "near_position": plan["near_position"],
            "far_position": plan["far_position"],
            "pairs": plan["pairs"],
            "_indices": plan["cancelled_indices"],
        }

    def _limit_plan(self, limit: int) -> dict:
        """锁内的限额方案（调用方需持有 ``self._lock``）。"""
        return self._build_limit_plan(
            self.state["near_position"],
            self.state["far_position"],
            self._active_orders(),
            limit,
            self.state["margin_limit"],
            self._book_token(),
        )

    def _plan_snapshot(self) -> tuple[int, int, list[dict], str, int]:
        """在锁内取一份账面快照，供锁外求解使用；活动单字典做浅拷贝。"""
        with self._lock:
            active = [dict(o) for o in self._active_orders()]
            return (
                self.state["near_position"],
                self.state["far_position"],
                active,
                self._book_token(),
                self.state["margin_limit"],
            )

    def preview_limit(self, payload: dict) -> dict:
        """只返回新限额下的撤单方案，不写入任何状态。

        求解在锁外完成（基于账面快照），因此求解期间仍可正常报成交；
        返回的 ``book_token`` 用于提交时校验账面是否仍是同一份。
        """
        limit = _parse_int(payload.get("limit"), "保证金限额", minimum=0)
        near, far, active, token, current_limit = self._plan_snapshot()
        plan = self._build_limit_plan(
            near, far, active, limit, current_limit, token
        )
        plan.pop("_indices", None)
        return {"plan": plan}

    def apply_limit(self, payload: dict) -> dict:
        """生效新限额：整笔撤销所选单据的未成交余量，与限额一起在同一把锁内提交。

        - 若仅持仓就超出新限额：报缺口（HTTP 409），原限额与委托照旧。
        - 若提交时账面（持仓 / 活动委托 / 当前限额）已与预览时不同：
          拒绝旧方案（HTTP 409，``stale=True``），提示按新账面重算。
        - 页面未提交 book_token 时，服务端总是按提交时的账面重新求解，
          因此旧方案同样无法撤单或改限额。
        """
        with self._lock:
            limit = _parse_int(payload.get("limit"), "保证金限额", minimum=0)
            supplied_token = payload.get("book_token")
            supplied_plan_id = payload.get("plan_id")
            expected_ids = payload.get("cancel_order_ids")
            if expected_ids is not None and not isinstance(expected_ids, list):
                raise ApiError("cancel_order_ids 必须是数组")

            token = self._book_token()
            if supplied_token is not None and supplied_token != token:
                self._log("拒绝限额调整：账面已变化，旧撤单方案失效，请按新账面重算")
                raise ApiError(
                    "账面（持仓 / 活动委托 / 当前限额）已变化，旧方案不可用，"
                    "请按新账面重新试算后再提交",
                    409,
                    extra={"stale": True, "book_token": token},
                )

            plan = self._limit_plan(limit)
            if not plan["feasible"]:
                public = {k: v for k, v in plan.items() if k != "_indices"}
                self._log(
                    f"拒绝限额调整：仅持仓保证金 {plan['current_margin']} 元"
                    f"已超新限额 {limit} 元，缺口 {plan['shortfall']} 元"
                    "（原限额和委托保持不变）"
                )
                raise ApiError(
                    f"仅持仓保证金已超出新限额，缺口 {plan['shortfall']} 元；"
                    "原限额和委托保持不变",
                    409,
                    extra={"plan": public, "stale": False},
                )

            # 若前端指定了具体撤单集合，校验它与本次重算的最优方案一致；
            # 不一致说明提交的是旧方案，拒绝。
            if expected_ids is not None:
                planned_ids = [row["order_id"] for row in plan["cancelled"]]
                if list(expected_ids) != planned_ids:
                    public = {k: v for k, v in plan.items() if k != "_indices"}
                    self._log("拒绝限额调整：提交的撤单方案与当前账面的最优方案不一致")
                    raise ApiError(
                        "撤单方案与当前账面不一致，旧方案不可用，"
                        "请按新账面重新试算后再提交",
                        409,
                        extra={"stale": True, "plan": public,
                               "book_token": self._book_token()},
                    )

            active = self._active_orders()
            cancelled_now = []
            for index in plan["_indices"]:
                order = active[index]
                cancelled_lots = order["remaining"]
                order["remaining"] = 0
                order["status"] = "cancelled"
                order["cancel_reason"] = CANCEL_REASON_LIMIT
                cancelled_now.append(order)
                self._log(
                    f"风控撤单 #{order['seq']}：{order['legs_text']}，"
                    f"整笔撤销未成交 {cancelled_lots} 手"
                    f"（已成交 {order['filled']} 手保留）"
                )

            previous_limit = self.state["margin_limit"]
            self.state["margin_limit"] = limit
            self._bump_book()
            self._log(
                f"限额调整：{previous_limit} 元 → {limit} 元，"
                f"撤销 {len(cancelled_now)} 笔共 {plan['cancelled_lots']} 手，"
                f"调整后最高保证金 {plan['max_margin']} 元"
            )
            snapshot = self.snapshot()
            public_plan = dict(plan)
            public_plan.pop("_indices", None)
            return {
                "snapshot": snapshot,
                "plan": public_plan,
                "plan_id": supplied_plan_id or plan["plan_id"],
                "cancelled_count": len(cancelled_now),
                "cancelled_lots": plan["cancelled_lots"],
            }

    def reset(self, payload: dict) -> dict:
        with self._lock:
            cash = _parse_int(payload.get("cash"), "账户资金", minimum=0)
            near = _parse_int(payload.get("near_position"), "期初近月净持仓")
            far = _parse_int(payload.get("far_position"), "期初远月净持仓")
            self._generation += 1
            self.state = _new_state()
            self.state["cash"] = cash
            # 重置演练后，以期初资金作为风控保证金限额
            self.state["margin_limit"] = cash
            self.state["near_position"] = near
            self.state["far_position"] = far
            self._log(
                f"初始化：资金 {cash} 元（同时作为保证金限额），"
                f"近月净持仓 {near:+d} 手，远月净持仓 {far:+d} 手"
            )
            return self.snapshot()

    def place_order(self, payload: dict, trial: bool = False) -> dict:
        """挂单；trial=True 时只做资金试算，不写入任何状态。"""
        with self._lock:
            kind = str(payload.get("kind", "")).strip()
            if kind not in ("single", "spread"):
                raise ApiError("单据类型 kind 必须是 single 或 spread")
            direction = str(payload.get("direction", "")).strip()
            if direction not in ("buy", "sell"):
                raise ApiError("方向 direction 必须是 buy 或 sell")
            leg = None
            if kind == "single":
                leg = str(payload.get("leg", "")).strip()
                if leg not in ("near", "far"):
                    raise ApiError("单腿单必须指定 leg=near 或 far")
            lots = _parse_int(
                payload.get("lots"), "手数", minimum=1, maximum=MAX_LOTS_PER_ORDER
            )

            if kind == "spread":
                near_delta, far_delta = margin.order_delta(kind, direction)
            else:
                near_delta, far_delta = margin.single_leg_delta(leg, direction)

            active = self._active_orders()
            if len(active) >= MAX_ACTIVE_ORDERS:
                raise ApiError(
                    f"活动挂单已达上限 {MAX_ACTIVE_ORDERS} 笔，"
                    "请先成交或撤销部分单据"
                )

            candidate = {
                "id": "trial" if trial else uuid.uuid4().hex[:8],
                "seq": (self.state["order_seq"] + 1) if not trial else -1,
                "kind": kind,
                "leg": leg,
                "direction": direction,
                "lots": lots,
                "filled": 0,
                "remaining": lots,
                "status": "active",
                "near_delta": near_delta,
                "far_delta": far_delta,
                "legs_text": margin.describe_legs(kind, leg, direction),
            }

            calc = self._recalc(extra_orders=[candidate])
            limit = self.state["margin_limit"]
            trial_result = {
                "accepted": calc["max_margin"] <= limit,
                "cash": self.state["cash"],
                "margin_limit": limit,
                "projected_max_margin": calc["max_margin"],
                "projected_current_margin": calc["current_margin"],
                "shortfall": max(0, calc["max_margin"] - limit),
                "projected_near": calc["near_position"],
                "projected_far": calc["far_position"],
                "projected_pairs": calc["pairs"],
                "combinations": calc["combinations"],
                "fills": [
                    {
                        "seq": active[i]["seq"] if i < len(active) else None,
                        "order_id": calc["order_ids"][i],
                        "fill_lots": qty,
                        "remaining": (
                            active[i]["remaining"]
                            if i < len(active)
                            else candidate["remaining"]
                        ),
                        "legs_text": (
                            active[i]["legs_text"]
                            if i < len(active)
                            else candidate["legs_text"]
                        ),
                        "is_candidate": i == len(active),
                    }
                    for i, qty in enumerate(calc["fills"])
                    if qty > 0
                ],
            }

            if trial:
                # 纯试算：不触碰持仓与挂单
                return {"trial": trial_result}

            if not trial_result["accepted"]:
                # 拒单：原持仓和挂单照旧
                self._log(
                    f"拒单：{candidate['legs_text']} {lots} 手，"
                    f"试算上限 {calc['max_margin']} 元 > 限额 {limit} 元"
                    f"（缺口 {trial_result['shortfall']} 元）"
                )
                raise ApiError(
                    "试挂超出保证金限额，拒单（原持仓和挂单保持不变）",
                    422,
                    extra={"trial": trial_result},
                )

            self.state["order_seq"] += 1
            candidate["id"] = uuid.uuid4().hex[:8]
            candidate["seq"] = self.state["order_seq"]
            self.state["orders"].append(candidate)
            self._bump_book()
            self._log(
                f"挂单 #{candidate['seq']}：{candidate['legs_text']} {lots} 手"
            )
            return {"snapshot": self.snapshot(), "trial": trial_result}

    def fill_order(self, order_id: str, payload: dict) -> dict:
        """登记成交：单腿独立成交；跨期两腿等量同步成交。"""
        with self._lock:
            order = self._get_order(order_id)
            if order["status"] != "active":
                raise ApiError(f"单据 #{order['seq']} 已{order['status']}，不可成交")
            qty = _parse_int(
                payload.get("lots"),
                "成交手数",
                minimum=1,
                maximum=order["remaining"],
            )

            self.state["near_position"] += order["near_delta"] * qty
            self.state["far_position"] += order["far_delta"] * qty
            order["filled"] += qty
            order["remaining"] -= qty
            if order["remaining"] == 0:
                order["status"] = "filled"
            self._bump_book()

            if order["kind"] == "spread":
                leg_note = (
                    f"近月 {order['near_delta'] * qty:+d} / "
                    f"远月 {order['far_delta'] * qty:+d}，两腿同步"
                )
            else:
                month = "近月" if order["leg"] == "near" else "远月"
                delta = order["near_delta"] if order["leg"] == "near" else order["far_delta"]
                leg_note = f"{month} {delta * qty:+d}"
            self._log(
                f"成交 #{order['seq']} {qty} 手（{leg_note}），"
                f"剩余 {order['remaining']} 手"
            )
            return self.snapshot()

    def cancel_order(self, order_id: str) -> dict:
        """撤单：只撤未成交部分，已成交部分保留。"""
        with self._lock:
            order = self._get_order(order_id)
            if order["status"] != "active":
                raise ApiError(f"单据 #{order['seq']} 已{order['status']}，不可撤销")
            cancelled = order["remaining"]
            if cancelled == 0:
                raise ApiError("该单没有可撤的未成交部分")
            order["remaining"] = 0
            order["status"] = "cancelled"
            self._bump_book()
            self._log(
                f"撤单 #{order['seq']}：撤销未成交 {cancelled} 手"
                f"（已成交 {order['filled']} 手保留）"
            )
            return self.snapshot()


def _parse_int(
    value: Any, field: str, minimum: int | None = None, maximum: int | None = None
) -> int:
    """严格整数解析：拒绝浮点、空白、非整数字符串。"""
    if isinstance(value, bool):
        raise ApiError(f"{field}必须是整数")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        result = int(value.strip())
    else:
        raise ApiError(f"{field}必须是整数")
    if minimum is not None and result < minimum:
        raise ApiError(f"{field}不能小于 {minimum}")
    if maximum is not None and result > maximum:
        raise ApiError(f"{field}不能大于 {maximum}")
    return result


def create_app() -> Flask:
    app = Flask(__name__)
    store = OrderStore()
    app.extensions["order_store"] = store

    @app.errorhandler(ApiError)
    def handle_api_error(err: ApiError):
        return jsonify({"error": err.message, **err.extra}), err.status

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/state")
    def get_state():
        return jsonify(store.snapshot())

    @app.post("/api/setup")
    def setup():
        return jsonify(store.reset(request.get_json(silent=True) or {}))

    @app.post("/api/orders")
    def place_order():
        result = store.place_order(request.get_json(silent=True) or {})
        return jsonify(result)

    @app.post("/api/orders/trial")
    def trial_order():
        result = store.place_order(request.get_json(silent=True) or {}, trial=True)
        return jsonify(result)

    @app.post("/api/limit/trial")
    def trial_limit():
        return jsonify(store.preview_limit(request.get_json(silent=True) or {}))

    @app.post("/api/limit")
    def apply_limit():
        return jsonify(store.apply_limit(request.get_json(silent=True) or {}))

    @app.post("/api/orders/<order_id>/fill")
    def fill_order(order_id: str):
        return jsonify(store.fill_order(order_id, request.get_json(silent=True) or {}))

    @app.post("/api/orders/<order_id>/cancel")
    def cancel_order(order_id: str):
        return jsonify(store.cancel_order(order_id))

    return app
