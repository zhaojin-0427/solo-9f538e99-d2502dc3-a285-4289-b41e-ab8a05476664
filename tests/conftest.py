"""pytest 公共夹具：每个测试用独立 SQLite 文件 + 依赖覆盖。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 测试期间避免在项目 data/ 下产生默认库（app 导入时即按 DB_PATH 建引擎）
os.environ.setdefault("DB_PATH", str(ROOT / "data" / "pytest-default.db"))

from app.db import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app import models  # noqa: E402,F401


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(
        f"sqlite:///{(tmp_path / 'test_yard.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def SessionFactory(engine):
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


@pytest.fixture
def client(SessionFactory):
    def _override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


DEMO_PAYLOAD = {
    "title": "测试示例",
    "tracks": [
        {"name": "T1", "capacity": 3},
        {"name": "T2", "capacity": 2},
        {"name": "T3", "capacity": 2},
    ],
    "inbound": ["C01", "C02", "C03", "C04", "C05", "C06", "C07"],
    "unload_order": ["C07", "C05", "C03", "C01", "C06", "C04", "C02"],
    "seal_track": "T3",
}

UNSOLVABLE_PAYLOAD = {
    "title": "无解示例",
    "tracks": [
        {"name": "T1", "capacity": 1},
        {"name": "T2", "capacity": 1},
        {"name": "T3", "capacity": 1},
    ],
    "inbound": [f"C{i:02d}" for i in range(1, 8)],
    "unload_order": [f"C{i:02d}" for i in range(7, 0, -1)],
    "seal_track": "T3",
}


def run_all_before(client, sid: str, fail_first: bool = False):
    """按接口语义把交检修前单据全部确认成功；可选首单先失败一次。返回最终会话 JSON。"""
    if fail_first:
        r = client.post(f"/api/sessions/{sid}/tickets/claim")
        assert r.status_code == 200, r.text
        tid = r.json()["ticket"]["id"]
        rf = client.post(f"/api/tickets/{tid}/report", json={"result": "failure", "note": "测试失败"})
        assert rf.status_code == 200 and rf.json()["applied"] is False
        s = client.get(f"/api/sessions/{sid}").json()
        assert s["yard"]["lead"][0] == "C01"  # 未移成，原位不变

    while True:
        r = client.post(f"/api/sessions/{sid}/tickets/claim")
        if r.status_code == 409 and r.json()["code"] == "BEFORE_PHASE_COMPLETE":
            break
        assert r.status_code == 200, r.text
        t = r.json()["ticket"]
        rr = client.post(f"/api/tickets/{t['id']}/report", json={"result": "success"})
        assert rr.status_code == 200, rr.text
        assert rr.json()["applied"] is True
    return client.get(f"/api/sessions/{sid}").json()
