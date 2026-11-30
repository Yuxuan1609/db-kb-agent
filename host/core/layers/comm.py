"""Comm Agents — deterministic LayerMessage protocol handlers (A2).

UpwardComm:   handles communication with the layer above.
DownwardComm: handles communication with the layer below.

Both are deterministic — no LLM involvement. They only serialize/deserialize
LayerMessage envelopes, keeping Manager free of protocol concerns.
"""
from core.layer_message import LayerMessage, MessageType


def _layer_index(name: str) -> int:
    aliases = {"l1": 1, "l0_5_1": 1, "l2": 2, "l3": 3}
    try:
        return aliases[name.lower()]
    except KeyError:
        raise ValueError(f"unknown communication layer: {name}") from None


def _validate(msg: LayerMessage, types: set[MessageType], step: int,
              layer: str | None = None) -> None:
    if not isinstance(msg, LayerMessage):
        raise TypeError("Comm requires a LayerMessage")
    if msg.type not in types:
        raise ValueError(f"unexpected message type: {msg.type.value}")
    if _layer_index(msg.target) - _layer_index(msg.source) != step:
        raise ValueError(f"non-adjacent or wrong direction: {msg.source} -> {msg.target}")
    if layer is not None and _layer_index(msg.target) != _layer_index(layer):
        raise ValueError(f"message target {msg.target} does not match receiver {layer}")


class UpwardComm:
    """Handles QUERY reception from above and RESPONSE/NOTIFY send to above."""

    def __init__(self, layer: str | None = None):
        self.layer = layer

    def receive(self, msg: LayerMessage):
        """Unpack LayerMessage to business dict for Manager.Process()."""
        _validate(msg, {MessageType.QUERY}, 1, self.layer)
        return msg.payload

    def wrap_response(self, payload, source: str, target: str,
                      trace_id: str, subtype: str = "") -> LayerMessage:
        msg = LayerMessage(
            source=source, target=target, type=MessageType.RESPONSE,
            payload=payload, trace_id=trace_id, subtype=subtype,
        )
        _validate(msg, {MessageType.RESPONSE}, -1)
        return msg

    def wrap_notify(self, payload, source: str, target: str,
                    trace_id: str) -> LayerMessage:
        msg = LayerMessage(
            source=source, target=target, type=MessageType.NOTIFY,
            payload=payload, trace_id=trace_id,
        )
        _validate(msg, {MessageType.NOTIFY}, -1)
        return msg


class DownwardComm:
    """Handles QUERY send to below and RESPONSE reception from below."""

    def __init__(self, layer: str | None = None):
        self.layer = layer

    def receive(self, msg: LayerMessage):
        """Unpack LayerMessage RESPONSE from below to business dict."""
        _validate(msg, {MessageType.RESPONSE, MessageType.NOTIFY}, -1, self.layer)
        return msg.payload

    def wrap_query(self, payload, source: str, target: str,
                   trace_id: str, subtype: str = "") -> LayerMessage:
        msg = LayerMessage(
            source=source, target=target, type=MessageType.QUERY,
            payload=payload, trace_id=trace_id, subtype=subtype,
        )
        _validate(msg, {MessageType.QUERY}, 1)
        return msg
