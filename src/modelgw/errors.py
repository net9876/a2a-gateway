"""Typed refusals of the contract (MGW-003). A text here never repeats content of a request."""

from __future__ import annotations

from typing import Any

STATUS = {
    "unsupported_field": 400,
    "invalid_request": 400,
    "unauthorized": 401,
    "budget_exceeded": 402,
    "forbidden": 403,
    "grant_refused": 403,
    "unknown_profile": 404,
    "not_found": 404,
    "already_dispatched": 409,
    "context_overflow": 413,
    "request_too_large": 413,
    "no_eligible_deployment": 422,
    "content_filtered": 422,
    "rate_limited": 429,
    "provider_unavailable": 502,
    "gateway_unavailable": 503,
    "deadline_exceeded": 504,
}


class GatewayError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        reason: str = "",
        retry_after: int | None = None,
        **extra: Any,
    ) -> None:
        """``reason`` is for the audit; ``extra`` goes to the caller next to the code."""
        super().__init__(code)
        self.code = code
        self.status = STATUS[code]
        self.message = message
        self.reason = reason or code
        self.retry_after = retry_after
        self.extra = extra

    def body(self) -> dict[str, Any]:
        error = {"type": "gateway_error", "code": self.code, "message": self.message}
        return {"error": {**self.extra, **error}}
