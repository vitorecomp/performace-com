"""Actionable platform errors with user-facing hints."""

from __future__ import annotations


class BenchError(Exception):
    """Base error for actionable benchmark failures."""

    exit_code: int = 1

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint

    def format_lines(self) -> list[str]:
        """Return CLI-ready error and optional hint lines."""
        lines = [f"error: {self.message}"]
        if self.hint:
            lines.append(f"hint: {self.hint}")
        return lines


class ConfigError(BenchError):
    """Raised when CLI options, .env, or environment settings are invalid."""


class ManifestError(BenchError):
    """Raised when benchmark.yaml or workload/scenarios.yaml fails schema checks."""

    exit_code: int = 2


class ValidationError(BenchError):
    """Raised when validation checks fail."""

    exit_code: int = 2


class BusError(BenchError):
    """Raised on bus transport, serialization, or key errors."""


class BusTimeout(BusError):
    """Raised when waiting for a bus object exceeds its timeout."""


class SubprocessError(BenchError):
    """Raised when a subprocess fails or times out."""

    def __init__(
        self,
        message: str,
        hint: str | None = None,
        *,
        returncode: int | None = None,
        stdout: str = "",
        stderr: str = "",
        timed_out: bool = False,
    ) -> None:
        super().__init__(message, hint=hint)
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out
