# 货场调车演练台（FastAPI + SQLite + Docker Compose）

货场要腾出**一条单端股道**交检修，其余车辆仍须**按卸车顺序**送上卸车线。
本项目用 FastAPI 实现一套可交互、可持久化、带求解器与单据状态机的调车演练：
填三条股道容量、从道口往里排列的车号（≤7 节）、卸车顺序和待封股道，
系统排出一套「可清空该道、封道后仍能交齐余车」的走法，
并按「领单 → 确认移成 → 更新车位 / 移未成原位续排 / 重报幂等」的现场作业方式执行，
三闸通过后才能交检修，封道后禁止取放；无解则停发并保留已确认车位。

启动后打开 **http://localhost:8000/docs** 即可在 Swagger UI 里逐接口演示；
根路径 **http://localhost:8000/** 是一个零依赖的中文可点击演示页。

---

## 1. 模型与规则（与题目逐条对应）

| 题目要求 | 本实现 |
| --- | --- |
| 三条单端股道各能停几节车 | `tracks:[{name,capacity}]`，恰好 3 条、名称唯一、容量 0–12 |
| 从道口往里排的车号（至多 7 节） | `inbound` 1–7 个唯一车号；`inbound[0]` 紧挨道口，是每步唯一可先牵的车 |
| 卸车顺序 | `unload_order` 必须是全部车号的一个排列；交车只允许下一辆单上车 |
| 待封股道 | `seal_track` 必须是三条股道之一 |
| 每步从道口牵一节，挪进股道须有空位 | 一步 = 一辆车的转移：源为道口首车或某股道**道口端**车；目标股道当前长度 `< capacity` |
| 单端股道的物理语义 | 单端股道只有道口端可摘挂，按 **LIFO 栈**处理，状态列表顺序为「道口端 → 里端」，推入插在栈顶（道口端） |
| 排一套可清空该道、封后仍能交齐的走法 | 增广图 Dijkstra 两阶段搜索：封道前 3 道可用；仅当待封道**实空**才开放零代价「封道标记」进入封道阶段；封道后禁用待封道、只用另外 2 道交齐 |
| 可先腾道，也可先顺路交车 | 搜索在所有合法检查点中按 `(全程牵车数, 封道前牵车数)` 字典序取优：先保证全程最省，同优时尽量早封道；方案同时包含腾道与顺路交车步骤 |
| 列出交检修前和全程各牵几次 | `pulls_before_maintenance` / `pulls_after_seal` / `pulls_total`，每个方案步骤计 1 次牵车 |
| 每次只领一单 | `POST .../tickets/claim` 若已有 `claimed` 单返回 `409 TICKET_ALREADY_CLAIMED` |
| 确认移成才更新车位 | `report success` 先用当前 SQLite 现场对该步做 `apply_move` 校验，通过才在同一事务内更新车位/计数；校验不过返回 `409 MOVE_NOT_CONFIRMED` 且不改车位 |
| 未移成就从原位续排 | `report failure` 不触碰现场，单据置 `failed`；可再次 `claim` 同一单（`attempts+1`）按原指令续排 |
| 重报不重记 | 客户端 `report_id` 唯一去重；对已 `succeeded` 单的任何重复回报返回 `duplicate=true`，车位与牵车计数只生效一次；回报流水可查 |
| 待封道实空 + 没有未回报的单 + 封后仍能交齐，才可交检修 | `POST .../handover` 三道闸门逐项校验，任一不过返回 `409` 与 `gates` 明细；第三闸以**当前已确认现场**为起点用另外两股重算最短路 |
| 交检修后禁止取放 | 会话进入 `sealed` 终态后，领单/回报/重排/重复封道一律 `409 SESSION_SEALED` / `HANDOVER_ALREADY_SEALED` |
| 无解停发，保留已确认车位 | 建场即求解；无解时 `phase=unsolvable`、不生成任何单据，初始（或当前）车位原样保留，领单/封道返回 `SESSION_UNSOLVABLE` |
| SQLite 存现场和单据 | 6 张表：`sessions / plan_revisions / yard_state / tickets / reports / audit_events` |
| Docker Compose 启动后在 /docs 演示 | 提供 `Dockerfile` + `docker-compose.yml`，`docker compose up --build` 后访问 `/docs` |

### 计数口径说明

一次「牵车」= 方案中的一个步骤（一节车经过道口完成一次转移，无论是
道口→股道、股道→股道、道口/股道→卸车线）。因此示例方案 13 步即全程牵 13 次；
其中第 1–8 步在交检修前执行（8 次），第 9–13 步是封道后用 T1/T2 完成的续作（5 次）。

---

## 2. 内置示例（打开页面即预填，或 `POST /api/demo/seed`）

填单：

```json
{
  "tracks": [{"name": "T1", "capacity": 3}, {"name": "T2", "capacity": 2}, {"name": "T3", "capacity": 2}],
  "inbound": ["C01","C02","C03","C04","C05","C06","C07"],
  "unload_order": ["C07","C05","C03","C01","C06","C04","C02"],
  "seal_track": "T3"
}
```

求解结果（确定性、可复现）：**交检修前牵 8 次，封后牵 5 次，全程 13 次**；
且「仅用 T1/T2 从初始现场无法直接交齐」（`two_track_direct_feasible=false`），
所以必须在封道前把 T3 当缓冲用一次、再把它清空，正好构成腾道检查点。

| # | 阶段 | 走法 |
| -- | -- | -- |
| 1 | 封前 | 从道口牵 C01 → 推入 T2 |
| 2 | 封前 | 从道口牵 C02 → 推入 T1 |
| 3 | 封前 | 从道口牵 C03 → 推入 T2 |
| 4 | 封前 | 从道口牵 C04 → 推入 T1 |
| 5 | 封前 | 从道口牵 C05 → 推入 **T3（待封道）** |
| 6 | 封前 | 从道口牵 C06 → 推入 T1 |
| 7 | 封前 | 从道口牵 C07 → 按单第 1 位交卸车线 |
| 8 | 封前 | 从 T3 道口端牵 C05 → 按单第 2 位交卸车线（**T3 就此实空 → 封道检查点**） |
| 9 | 封后 | 从 T2 牵 C03 → 第 3 位交 |
| 10 | 封后 | 从 T2 牵 C01 → 第 4 位交 |
| 11 | 封后 | 从 T1 牵 C06 → 第 5 位交 |
| 12 | 封后 | 从 T1 牵 C04 → 第 6 位交 |
| 13 | 封后 | 从 T1 牵 C02 → 第 7 位交 |

检查点现场：道口空；T1=`[C06,C04,C02]`（道口端→里端），T2=`[C03,C01]`，T3=`[]`；
已交 `[C07,C05]`。封后 5 步把余车按单交齐，整条方案已被独立模拟器逐步复核。

无解样例（自测与脚本中使用）：三条道容量均为 1、7 车正序入列却要求反序交
（`C07..C01`）——必须先把 C01–C03 占满三条道才能够到 C07，但此时无空位继续腾车，
求解器正确判定无解、不发单。

---

## 3. 目录结构

```
/workspace
├── app/
│   ├── main.py            # FastAPI 入口、异常处理、CORS、/ 演示页、生命周期建表
│   ├── config.py          # DATABASE_URL / DB_PATH 等配置（环境变量覆盖）
│   ├── db.py              # SQLAlchemy 引擎、会话、Base、init_db
│   ├── models.py          # 6 张 SQLite 表的 ORM 模型
│   ├── schemas.py         # Pydantic 请求/响应契约（/docs 中文说明与示例）
│   ├── domain.py          # 现场模型、合法移动、校验、BFS 与两阶段 Dijkstra 求解器
│   ├── services.py        # 填单校验、排产落库、领单/回报/封道/重排状态机
│   ├── errors.py          # ApiError(code, message, status)
│   ├── routers/
│   │   ├── sessions.py    # 会话/方案/领单/封道/事件/示例种子
│   │   └── tickets.py     # 单据回报（幂等）
│   └── web/index.html     # 零依赖中文演示页（原生 JS）
├── tests/                 # pytest：16 个用例（领域 + HTTP + SQLite）
├── scripts/
│   ├── verify_planner.py  # 求解器离线自检（示例 + 无解 + 100 随机场景）
│   └── walkthrough.py     # 对运行中的服务做完整在线演练（纯标准库）
├── requirements.txt / requirements-dev.txt
├── Dockerfile / docker-compose.yml / .dockerignore
└── README.md
```

---

## 4. 运行方式

### 方式 A：Docker Compose（题目指定）

```bash
docker compose up --build
# 首次启动后：
#   接口文档  http://localhost:8000/docs
#   中文演示页 http://localhost:8000/
#   健康检查  http://localhost:8000/health
```

SQLite 库在容器内 `/data/yard.db`，由命名卷 `yard-data` 持久化；
可用 `docker compose logs -f` 看日志，`docker compose down` 停止（加 `-v` 清卷）。
Compose 自带 `healthcheck`（调用 `/health`）。

### 方式 B：本地 Python 运行（已在本环境实测）

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 可选：自定义库位置
DB_PATH=/tmp/yard.db python3 -m uvicorn app.main:app --port 8000
```

### 方式 C：自测

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest tests/ -q          # 16 passed
python3 scripts/verify_planner.py    # 求解器自检：ALL CHECKS PASSED
# 服务启动后另开终端：
python3 scripts/walkthrough.py http://127.0.0.1:8000
```

---

## 5. /docs 推荐演示动线

1. `POST /api/demo/seed`（或在页面点「一键建场并自动演练到交检修」）得到示例会话，
   响应里 `plan.steps` 是 13 步走法、`plan.trace` 是每步后的现场快照。
2. `POST /api/sessions/{id}/tickets/claim` 领第 1 单；
   可先 `POST /api/tickets/{tid}/report` 报 `{"result":"failure"}` 看车位不变，
   再领同一单、报 `{"result":"success","report_id":"..."}`。
3. 循环领单/成功回报，直到领单返回 `409 BEFORE_PHASE_COMPLETE`
   （示例正好 8 张封前单，`confirmed_pulls_before=8`，T3 为空、已交 C07/C05）。
4. `POST /api/sessions/{id}/handover`：返回三闸结果与封后 5 步续作；
   之后再领单/回报均为 409。
5. 用「容量全 1 + 反序交」payload 调 `POST /api/sessions` 看 `phase=unsolvable`、
   零单据、车位保留。
6. `GET /api/sessions/{id}/events` 看完整审计流水；直接查 SQLite 六张表核对落库。

主要错误码：`SESSION_NOT_FOUND / BAD_*（422 填单）/ TICKET_ALREADY_CLAIMED /
TICKET_NOT_CLAIMED / BEFORE_PHASE_COMPLETE / MOVE_NOT_CONFIRMED /
GATE_SEAL_NOT_EMPTY / GATE_OPEN_TICKETS / GATE_POST_SEAL_INFEASIBLE /
SESSION_SEALED / HANDOVER_ALREADY_SEALED / SESSION_UNSOLVABLE`。

---

## 6. 已完成的自测与实测结果（2026-12-05，本沙箱）

- **单元/集成测试**：`python3 -m pytest tests/ -q` → **16 passed**（约 3 s）。
  覆盖：示例计数与全方案独立模拟、单车零前段直封、无解判定、移动校验规则、
  LIFO 栈序、60 个随机方案模拟；HTTP 全流程（失败保位/重领/幂等/双领冲突/
  三闸封道/封后禁取放/重排续作/填单校验/直接改库触发 `GATE_SEAL_NOT_EMPTY`/
  SQLite 行数核对/会话列表）。
- **求解器自检** `scripts/verify_planner.py` → `ALL CHECKS PASSED`：
  示例输出 8/5/13 且整条方案模拟通过；无解样例正确；100 个随机场景全部合法。
- **真实 uvicorn + HTTP 在线演练** `scripts/walkthrough.py` →
  `WALKTHROUGH PASSED ✅`：对 `127.0.0.1:8000` 真实服务走完第 5 节全部动线，
  关键实测：
  - 示例建场计数 `8 / 5 / 13`；提前封道 `409 GATE_OPEN_TICKETS`；
  - 首单失败后 `T2=[]、道口首车仍 C01`；重领同一单 `attempts=2`；
    `report_id` 重报与已完成单重报均 `duplicate=true`，计数不重复；
  - 8 张封前单确认后 `confirmed_pulls_before=8`、`T3=[]`、`delivered=[C07,C05]`；
  - 交检修三闸全 `pass=true`，封后续作 5 牵（第 3–7 位交车文案正确）；
  - 封后领单/回报/重复封道分别 `SESSION_SEALED / SESSION_SEALED /
    HANDOVER_ALREADY_SEALED`；
  - 无解场景 `phase=unsolvable、tickets=0`，领单 `SESSION_UNSOLVABLE`；
  - SQLite 核对：`sessions=2、plan_revisions=2、yard_state=2、tickets=13、
    reports=9（失败1+成功8，重复回报未新增行）、audit_events=21`。
- **静态校验**：`/docs`、`/openapi.json`（10 个路径）、`/`（29.5 KB 演示页）均 200；
  页面内联脚本经 `node --check` 语法通过；`docker-compose.yml` 经 YAML 解析通过。
- 运行环境：Python 3.11.2；已安装验证版本 FastAPI 0.165.2 / Uvicorn 0.55.0 /
  SQLAlchemy 2.1.10 / Pydantic 2.14.4 / pytest 9.2.0 / httpx 0.29.0
  （`requirements.txt` 用兼容下限，Docker 镜像基于 `python:3.11-slim`）。

---

## 7. 待补事项 / 已知边界

1. **本沙箱没有容器运行时**（无 `docker`/`podman`/daemon，且为非 root），
   因此 `docker compose up --build` 未在本机实际构建运行；Dockerfile 与 compose
   已做 YAML/路径/启动命令核对，应用本身已用同一 Python 版本以 uvicorn 实测通过。
   在带 Docker 的环境中按第 4 节 A 方式启动即可。
2. 求解器为规模受限的精确 BFS/Dijkstra（车 ≤7、容量现实取值 0–4 时毫秒~百毫秒级；
   极端大容量随机配置最坏约 2 s，并有状态上限保护）。若以后放宽车数/容量，
   可换 A* / 迭代加深或加剪枝。
3. 演练台按题意把「交检修」设为终态：封后 5 步续作只作为方案留档与
   `handover` 响应中的 `post_seal_plan` 返回，不提供封道后的执行接口
   （题目明确「此后禁止取放」）。若需要「封道后继续在系统里执行余车」的模式，
   可加一个独立的「检修后复盘」会话类型。
4. 目前为单机单用户演练，无鉴权与多租户；SQLite 适合演示与小规模训练，
   生产化可换 PostgreSQL（`DATABASE_URL` 已预留）并加账号/权限。
5. 演示页为无构建原生 JS，覆盖主要操作；未做浏览器端自动化截图回归
   （已做 JS 语法检查与接口级全流程测试）。
