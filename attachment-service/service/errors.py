"""Shared error type for the attachment service.

The storage layer raises :class:`ServiceError`; the HTTP layer maps it to a
JSON response with a stable machine-readable ``code``.
"""

from __future__ import annotations


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str, *, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        body = {"code": self.code, "message": self.message}
        if self.details:
            body["details"] = self.details
        return body


def bad_request(code: str, message: str, **details) -> ServiceError:
    return ServiceError(400, code, message, details=details)


def unauthorized(message: str = "missing or invalid credentials") -> ServiceError:
    return ServiceError(401, "UNAUTHORIZED", message)


def forbidden(code: str = "FORBIDDEN", message: str = "role or ownership check failed", **d) -> ServiceError:
    return ServiceError(403, code, message, details=d)


def not_found(code: str = "NOT_FOUND", message: str = "resource not found", **d) -> ServiceError:
    return ServiceError(404, code, message, details=d)


def conflict(code: str, message: str, **d) -> ServiceError:
    return ServiceError(409, code, message, details=d)


def gone(code: str, message: str, **d) -> ServiceError:
    return ServiceError(410, code, message, details=d)
