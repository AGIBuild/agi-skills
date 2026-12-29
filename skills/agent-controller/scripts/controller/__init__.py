"""Cohesive controller package for agent-controller (Desktop-First + hardened CLI fallback).

Architecture layers:
- `models`: Typed value objects (`ChatGuard`, `BaselineSignal`, `PendingTurn`, `ReconciledTurn`) & output helpers.
- `session_store`: `SessionRepository` persistence, JSONL ledger, and GC.
- `stores` / `session_reader`: Strategy + Registry + Chain of Responsibility native read-only store readers.
- `driver_manager` / `desktop_transport`: `DriverBuildManager`, `AdapterSpecRegistry`, and `DesktopDriverClient`.
- `cli_fallback`: `CliTargetAdapter` Strategy + `CliTargetRegistry` headless CLI fallback.
- `transports`: `SessionTransport` Strategy + `TransportRegistry` + `DesktopTurnReconciler`.
- `updater` / `matrix_verify` / `commands` / `self_test`: Install strategies, matrix scenarios, and CLI commands.
"""

