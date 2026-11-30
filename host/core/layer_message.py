from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class MessageType(Enum):
    QUERY = "QUERY"
    RESPONSE = "RESPONSE"
    NOTIFY = "NOTIFY"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class LayerMessage:
    source: str
    target: str
    type: MessageType
    payload: Any
    trace_id: str
    subtype: str = ""
    timestamp: datetime = field(default_factory=_utc_now)
    metadata: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("source", "target", "trace_id", "subtype"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")
            if name in {"source", "target"} and not value.strip():
                raise ValueError(f"{name} must not be empty")
        if not isinstance(self.type, MessageType):
            raise TypeError("type must be a MessageType")
        if not isinstance(self.timestamp, datetime):
            raise TypeError("timestamp must be a datetime")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata must be a dict")
