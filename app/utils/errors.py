"""统一错误模型。

约定：对外只暴露稳定的 code + 面向用户的安全 message；
原始异常（可能含服务器绝对路径）只写服务端日志，绝不进入 HTTP 响应。
"""

from __future__ import annotations


class ToolError(Exception):
    """可被安全转换为 JSON 响应的业务异常。"""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


# ---- 错误码 ----
INVALID_FILE_TYPE = "INVALID_FILE_TYPE"
INVALID_FILE_CONTENT = "INVALID_FILE_CONTENT"
FILE_TOO_LARGE = "FILE_TOO_LARGE"
EMPTY_FILE = "EMPTY_FILE"
CORRUPT_FILE = "CORRUPT_FILE"
ENCRYPTED_FILE = "ENCRYPTED_FILE"
PDF_PARSE_FAILED = "PDF_PARSE_FAILED"
EXCEL_PARSE_FAILED = "EXCEL_PARSE_FAILED"
INTERNAL_ERROR = "INTERNAL_ERROR"
UNAUTHORIZED = "UNAUTHORIZED"
AUTH_NOT_CONFIGURED = "AUTH_NOT_CONFIGURED"


def internal_error() -> ToolError:
    """未预期异常的统一对外文案。"""
    return ToolError(
        INTERNAL_ERROR,
        "服务处理该文件时发生内部错误，请稍后重试或联系管理员。",
        status_code=500,
    )
