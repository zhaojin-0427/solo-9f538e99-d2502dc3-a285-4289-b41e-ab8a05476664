"""统一业务异常 -> HTTP 错误响应。"""
from __future__ import annotations

from typing import Any, Optional


class ApiError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400, detail: Optional[Any] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.detail = detail
