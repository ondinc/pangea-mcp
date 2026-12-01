"""Client-side constants and error primitives for Pangea."""

import json

MAX_UPLOAD = 128 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024


class Fault(Exception):
    """Structured error raised by client-side validation and HTTP calls."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def encoded(value: object) -> str:
    """Serialize JSON canonically for deterministic upload sizing checks."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))
