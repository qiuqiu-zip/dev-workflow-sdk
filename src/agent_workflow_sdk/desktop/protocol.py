from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4


PROTOCOL_VERSION = "awf-desktop.v1"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_request_id() -> str:
    return f"req-{uuid4().hex}"


@dataclass(slots=True)
class ProtocolEnvelope:
    kind: str
    payload: dict[str, Any]
    request_id: str = field(default_factory=new_request_id)
    protocol_version: str = PROTOCOL_VERSION
    idempotency_key: str = ""
    created_at: str = field(default_factory=utc_now)
    event_seq: int | None = None
    error: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "protocol_version": self.protocol_version,
            "request_id": self.request_id,
            "kind": self.kind,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at,
            "payload": self.payload,
        }
        if self.event_seq is not None:
            data["event_seq"] = self.event_seq
        if self.error is not None:
            data["error"] = self.error
        return data


def ok_envelope(kind: str, payload: dict[str, Any], *, request_id: str = "") -> dict[str, Any]:
    return ProtocolEnvelope(kind=kind, payload=payload, request_id=request_id or new_request_id()).to_dict()


def error_envelope(code: str, message: str, *, status: int, request_id: str = "") -> dict[str, Any]:
    return ProtocolEnvelope(
        kind="error",
        payload={},
        request_id=request_id or new_request_id(),
        error={"code": code, "message": message, "http_status": status},
    ).to_dict()
