"""运行配置：数据库位置等均可通过环境变量覆盖（Docker 中挂卷到 /data）。"""
from __future__ import annotations

import os
from pathlib import Path


def _default_db_url() -> str:
    db_path = os.environ.get("DB_PATH", "data/yard.db")
    p = Path(db_path)
    if not p.is_absolute():
        # 相对于项目根目录（app/ 的上一级）
        root = Path(__file__).resolve().parent.parent
        p = root / p
    p.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{p.as_posix()}"


DATABASE_URL: str = os.environ.get("DATABASE_URL") or _default_db_url()
APP_NAME = "货场调车演练台"
MAX_CARS = 7
TRACK_COUNT = 3
