# 期货跨期保证金演练台（Flask）

用**合成数据**演练同一品种近月 / 远月合约的跨期保证金：交易员设置期初净持仓与
账户资金后，可在网页上挂单、报成交、撤余单，并实时看到“所有挂单任意成交组合下
的最高保证金”及一组达到该值的成交手数。风控员还能录入更低的**保证金限额**，
系统自动挑选需整笔撤销余量的委托，使保留委托在任意成交组合下都不超新限额，且
撤销的剩余手数合计最少。

## 一、功能与业务规则

| 主题 | 规则 |
| --- | --- |
| 期初设置 | 账户资金（元，非负整数）、近月/远月期初净持仓（手，带方向，正多负空），可随时重置演练 |
| 保证金限额 | 风控上限（元，非负整数）；**重置演练后期初资金即为限额**，也可随时调低或调高 |
| 挂单数量 | 活动挂单最多 **12 笔**，每笔最多 **10 手**、最少 1 手 |
| 单腿单 | 指定近月或远月、买/卖，可独立成交任意 1..剩余 手 |
| 跨期单 | 一买一卖：买单 = 近月 `+1` / 远月 `-1`，卖单相反；两腿**等量同步成交** |
| 保证金 | `100 × (|近月净持仓| + |远月净持仓|) − 80 × 反向配对数`，配对数 = 两月方向相反时的 `min(|近月|, |远月|)` |
| 上限试算 | 考虑每张活动挂单从 **0 手到剩余手数**的全部成交组合，取最高保证金，并给出一组成交手数 |
| 挂单校验 | 试挂后若上限 > **保证金限额**则**拒单（HTTP 422）**，响应携带完整试算结果；原持仓与挂单不变 |
| 限额调整 | 录入新限额后预演撤单方案：整笔撤销所选单据的未成交余量，保留单据在**任意成交组合**下保证金 ≤ 新限额，且撤销的剩余手数合计最少；新限额与撤单在同一笔提交中一起生效 |
| 仅持仓超限 | 若仅持仓保证金就 > 新限额，报出缺口（HTTP 409），**原限额与委托照旧** |
| 并发与一致性 | 求解在锁外完成，**求解期间仍可报成交**；提交时按持仓 / 活动委托 / 当前限额校验账面（`book_token`），已变化则拒绝旧方案（HTTP 409，`stale=true`），旧方案既不能撤单也不能改限额 |
| 登记成交 | 同步更新两月净持仓与单据已成交/剩余手数，全部成交后状态置为“全部成交”，并重算上限 |
| 撤单 | 只撤未成交部分（已成交部分保留），状态置为“已撤销”，并重算上限；风控调整撤单标记原因为“风控撤销” |
| 纯试算接口 | `POST /api/orders/trial`、`POST /api/limit/trial` 只返回试算结果，不写入任何状态 |

## 二、为什么只需枚举“每张单 0 手 / 全部成交”（2^N 个顶点）

记两月净持仓为 `(x, y)`，保证金函数为

```
M(x, y) = 100|x| + 100|y| − 80·pairs(x, y)
pairs(x, y) = min(|x|, |y|)  当 xy < 0，否则为 0
```

- `100|x| + 100|y|` 是凸函数；
- 在任一象限内 `pairs` 是线性函数；跨越坐标轴 / 对冲区边界时，`−80·pairs`
  的斜率单调不减（例如固定 `y < 0`、`x` 从负到正：先斜率 `−20`（对冲区），
  过 `x=0` 后斜率 `+100`），因此 `−80·pairs` 也是凸的；
- 故 `M(x, y)` 是凸的逐段线性函数。

每张挂单成交 `q_i` 手可在区间 `[0, remaining_i]` 内任意整数取值，最终持仓是
`q_i` 的线性函数，复合后的保证金在“成交手数盒子”上仍为凸函数。**凸函数在盒子
（含整数格点）上的最大值必在顶点取得**，即每张单要么不成交、要么全部成交。
因此枚举 `2^N`（`N ≤ 12`，最多 4096）个顶点即可严格求出题目要求的最大值；
测试中的 `worst_case_bruteforce` 会对 300 组随机小场景做逐手全枚举交叉验证。

### 限额调整的求解（`plan_cancellation`）

撤单方案复用同一凸性结论：对活动单的每个子集 `Q` 先算“Q 全成交”的保证金
`value[Q]`，再用子集最大值变换（SOS DP）`worst[R] = max{value[Q] | Q ⊆ R}`
得到“只保留 R 时任意成交组合的最高保证金”。在 `worst[R] ≤ 新限额` 的 R 中，
取被撤销剩余手数最少者（平手先少撤单据、再按单序）。复杂度 `O(N·2^N)`，
12 笔单据实测毫秒级；测试中与“逐子集 + 逐手暴力枚举”交叉验证最优性。

## 三、运行方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器以 gunicorn 单 worker + 8 线程运行（演练状态保存在进程内存中，由锁保护，
故必须保持单 worker）。停止：`docker compose down`。

### 本地直接运行

```bash
pip install -r requirements.txt
python wsgi.py            # http://localhost:8000
```

### 自测

```bash
python -m pytest tests/ -q
```

## 四、HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 演练页面 |
| GET | `/api/state` | 当前完整状态（资金、限额、持仓、当前/最高保证金、`book_token`、单据、日志） |
| POST | `/api/setup` | 重置演练：`{cash, near_position, far_position}`，限额同步设为期初资金 |
| POST | `/api/orders` | 挂单：`{kind: single\|spread, leg: near\|far（单腿必填）, direction: buy\|sell, lots}` |
| POST | `/api/orders/trial` | 纯试算，不入账，返回同结构的试算结果 |
| POST | `/api/orders/<id>/fill` | 登记成交：`{lots}`（1..剩余手数） |
| POST | `/api/orders/<id>/cancel` | 撤销未成交部分 |
| POST | `/api/limit/trial` | 预演限额调整：`{limit}`，返回撤单方案与 `book_token`，不入账 |
| POST | `/api/limit` | 生效限额：`{limit, book_token?, plan_id?, cancel_order_ids?}` |

拒单响应示例（HTTP 422）：

```json
{
  "error": "试挂超出保证金限额，拒单（原持仓和挂单保持不变）",
  "trial": {
    "accepted": false,
    "margin_limit": 600,
    "projected_max_margin": 900,
    "shortfall": 300,
    "fills": [{"order_id": "...", "fill_lots": 10, "is_candidate": true, "...": "..."}]
  }
}
```

限额调整预演响应（`/api/limit/trial`）：

```json
{
  "plan": {
    "plan_id": "…",
    "book_token": "v2-…",
    "feasible": true,
    "limit": 900,
    "current_limit": 6000,
    "current_margin": 220,
    "max_margin": 900,
    "limit_headroom": 0,
    "shortfall": 0,
    "cancelled_lots": 8,
    "cancelled_count": 1,
    "cancelled": [{"order_id": "...", "seq": 1, "remaining": 8, "filled": 0, "...": "..."}],
    "retained": [{"order_id": "...", "seq": 2, "remaining": 6, "fill_lots": 6}],
    "combinations": 4,
    "retained_combinations": 2,
    "near_position": 6,
    "far_position": 0,
    "pairs": 0
  }
}
```

生效时带上预演返回的 `book_token` 与 `cancel_order_ids`：若账面已变化（成交、
挂单、撤单或限额变化），返回 HTTP 409 且 `stale=true`，不撤单也不改限额；
不带 `cancel_order_ids` 时服务端总是按提交时的账面重新求解。

## 五、目录结构

```
app/
  margin.py            # 保证金公式、配对、顶点枚举/暴力枚举、限额撤单方案（纯函数）
  server.py            # Flask 路由、内存状态、账面校验与业务校验（线程锁）
  templates/index.html # 单页界面
  static/app.js        # 前端交互（挂单/成交/撤单/试算弹窗/限额预演与生效/渲染）
  static/styles.css
tests/                 # pytest：引擎公式、随机交叉验证、撤单最优性、API 全流程
Dockerfile, docker-compose.yml, wsgi.py, requirements.txt
```

## 六、已知限制

- 状态为单进程内存存储，重启容器即恢复默认演示场景；未做持久化与多实例部署。
- 仅模拟同品种两个合约月，不处理手续费、涨跌停、部分成交回报推送等真实交易细节。
- 账面校验基于单进程内存版本号与内容摘要；多 worker / 多实例部署时需换成共享存储
  并保留相同的乐观并发校验。
