"""FastAPI 应用入口：货场调车演练台。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
Docker Compose：``docker compose up --build`` 后访问 http://localhost:8000/docs
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from . import __version__  # noqa: F401
from .db import init_db
from .errors import ApiError
from .routers import sessions as sessions_router
from .routers import tickets as tickets_router

WEB_INDEX = Path(__file__).resolve().parent / "web" / "index.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="货场调车演练台 API",
    version="1.0.0",
    description=(
        "## 场景\n"
        "货场要腾出一条**单端股道**交检修，其余车仍须按**卸车顺序**送上卸车线。\n\n"
        "## 模型约定\n"
        "- 填三条单端股道各自容量；车号按**从道口往里**排列（≤7 节），`inbound[0]` 紧挨道口，每步只能先牵它。\n"
        "- 单端股道只有道口一端可摘挂，按 LIFO 栈处理：列表顺序为「道口端 → 里端」。\n"
        "- 每一步 = 牵一节车：源只能是道口首车或某股道的道口端车；去向须是**有空位**的股道，或按卸车单交卸车线。\n"
        "- 求解器给出带封道检查点的两阶段走法：封道前三道可用；在**待封道实空**的检查点交检修；"
        "封道后仅用另外两股也能按单交齐。\n"
        "- 计数口径：每个方案步骤（每牵一节）计 1 次；`pulls_before_maintenance` 为交检修前牵车数，"
        "`pulls_total` 为全程牵车数。\n\n"
        "## 演练操作语义\n"
        "1. `POST /api/sessions` 填单建场并自动排产（无解则 `phase=unsolvable`、不发单，保留现场）。\n"
        "2. 对交检修前的单据循环 `POST /api/sessions/{id}/tickets/claim` 领一单（每次只领一单），"
        "再 `POST /api/tickets/{tid}/report` 回报 `success/failure`。\n"
        "3. 只有 `success` 且通过当前车位校验才更新现场；`failure` 车位不变，可重新领同一单从原位续排；\n"
        "   同一单的并发回报按会话串行闸裁决，**先入账并提交的有效回报为准**，相反的落败回报返回 "
        "`409 TICKET_REPORT_CONFLICT` 且不改车位/单据/牵数/流水（也可在闸忙时返回 `REPORT_IN_PROGRESS` 提示稍后重发）。\n"
        "4. `report_id` 全局唯一：同一号重发**本单原结果**返回 `duplicate=true`、原流水与**那次办理后**的车位快照；"
        "同一号填到**别的单**返回 `409 REPORT_ID_CONFLICT`；对已完成单的无号重复回报仍幂等。\n"
        "5. 三闸（待封道实空 / 无未回报单 / 封后仍能交齐）通过后 `POST /api/sessions/{id}/handover` 交检修；"
        "此后所有取放与回报返回 409。\n\n"
        "SQLite 持久化现场与单据（旧卷中的已办回报同样支持上述重发/冲突判定）；"
        "根路径 `/` 提供可点击的中文演示页。"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(sessions_router.router)
app.include_router(tickets_router.router)


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": exc.code, "message": exc.message, "detail": exc.detail},
    )


@app.get("/", include_in_schema=False, summary="中文演示页")
def index() -> FileResponse:
    return FileResponse(WEB_INDEX)


@app.get("/health", tags=["系统"], summary="根路径健康检查")
def root_health() -> dict[str, str]:
    return {"status": "ok"}
