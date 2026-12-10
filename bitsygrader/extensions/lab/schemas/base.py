import json
from typing import Any, Generic, Optional, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


def extract_upstream_error(exc: Exception, default_prefix: str = "Request failed") -> tuple[str, int]:
    status_code = getattr(exc, "status_code", None)
    response_text = getattr(exc, "response_text", None)

    if response_text:
        try:
            parsed = json.loads(response_text)
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict) and err.get("message"):
                    code = int(err.get("code") or status_code or 500)
                    return str(err["message"]), code
                if isinstance(err, str) and err:
                    return err, int(status_code or 500)
        except Exception:
            pass

    if isinstance(status_code, int) and 400 <= status_code < 600:
        return f"{default_prefix}: {exc}", status_code
    return f"{default_prefix}: {exc}", 500


class LabAPIResponse(BaseModel, Generic[T]):
    success: bool
    data: Optional[T] = None
    error: Optional[str] = None
    status_code: Optional[int] = Field(default=None, exclude=True)

    @classmethod
    def success_response(cls, data: Any, status_code: int = 200) -> "LabAPIResponse":
        return cls(success=True, data=data, error=None, status_code=status_code)

    @classmethod
    def error_response(cls, message: str, status_code: int = 500) -> "LabAPIResponse":
        return cls(success=False, data=None, error=message, status_code=status_code)

    @classmethod
    def from_exception(
        cls,
        exc: Exception,
        default_prefix: str = "Request failed",
    ) -> "LabAPIResponse":
        message, code = extract_upstream_error(exc, default_prefix=default_prefix)
        return cls.error_response(message, status_code=code)
