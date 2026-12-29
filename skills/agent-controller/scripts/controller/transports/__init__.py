"""Strategy Registry mapping transport names ('desktop', 'cli') to SessionTransport instances."""

from __future__ import annotations

from .base import SessionTransport, is_pretty
from .cli import CliSessionTransport
from .desktop import DesktopSessionTransport
from .reconciler import DEFAULT_RECONCILER, DesktopTurnReconciler


class TransportRegistry:
    """Registry decoupling CLI command handlers from concrete transport implementations."""

    def __init__(self, transports: tuple[SessionTransport, ...] = ()) -> None:
        self._transports: dict[str, SessionTransport] = {}
        for transport in transports:
            self.register(transport)

    def register(self, transport: SessionTransport) -> None:
        self._transports[transport.name.lower()] = transport

    def get(self, name: str) -> SessionTransport:
        key = name.lower()
        transport = self._transports.get(key)
        if transport is None:
            raise ValueError(f"Unsupported transport '{name}'. Registered: {', '.join(sorted(self._transports))}.")
        return transport

    def keys(self) -> tuple[str, ...]:
        return tuple(self._transports.keys())


DEFAULT_TRANSPORT_REGISTRY = TransportRegistry((DesktopSessionTransport(), CliSessionTransport()))

__all__ = [
    "CliSessionTransport",
    "DEFAULT_RECONCILER",
    "DEFAULT_TRANSPORT_REGISTRY",
    "DesktopSessionTransport",
    "DesktopTurnReconciler",
    "SessionTransport",
    "TransportRegistry",
    "is_pretty",
]
