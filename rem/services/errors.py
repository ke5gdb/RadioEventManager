"""Shared business-rule error for services (``status`` is a suggested HTTP status)."""

from __future__ import annotations


class ServiceError(ValueError):
    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status
