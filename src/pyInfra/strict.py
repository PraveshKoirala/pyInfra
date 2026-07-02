"""Strict transaction support.

A strict block is a durability barrier. It first flushes eventual work, then runs
strict domain writes inside one SQLite transaction. Memory changes are published
only after SQLite commits.
"""

from __future__ import annotations

import sys
from contextlib import AbstractContextManager
from types import TracebackType
from typing import Callable, Literal


class StrictContext:
    """Context manager returned by ``infra.strict()``."""

    def __init__(self, infra) -> None:
        self._infra = infra
        self._command_context: AbstractContextManager[None] | None = None
        self._outermost = False

    def __enter__(self) -> "StrictContext":
        self._command_context = self._infra._orchestrator.command()
        self._command_context.__enter__()

        try:
            if self._infra._strict_depth > 0:
                self._infra._strict_depth += 1
                return self

            self._outermost = True
            self._infra.flush()
            self._infra._store.begin()
            self._infra._strict_depth = 1
            self._infra._strict_after_commit = []
            return self
        except BaseException:
            # If flush()/begin() fails the with-statement never calls __exit__,
            # so the orchestrator lock must be released here (not left to GC).
            self._command_context.__exit__(*sys.exc_info())
            self._command_context = None
            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        try:
            if not self._outermost:
                self._infra._strict_depth -= 1
                return False

            if exc_type is not None:
                try:
                    self._infra._store.rollback()
                finally:
                    self._infra._strict_after_commit = []
                    self._infra._strict_depth = 0
                return False

            try:
                self._infra._store.commit()
            except BaseException:
                # A failed COMMIT (disk full, SQLITE_BUSY) can leave the
                # transaction open. Reset strict state first so later strict()
                # blocks start fresh transactions instead of silently joining
                # this doomed one, then roll back best-effort.
                self._infra._strict_after_commit = []
                self._infra._strict_depth = 0
                try:
                    self._infra._store.rollback()
                except Exception:
                    pass
                raise
            actions = self._infra._strict_after_commit
            self._infra._strict_after_commit = []
            self._infra._strict_depth = 0
            for action in actions:
                action()
            return False
        finally:
            if self._command_context is not None:
                self._command_context.__exit__(exc_type, exc, tb)


def in_strict_transaction(infra) -> bool:
    """Return True when code is running inside ``infra.strict()``."""
    return infra._strict_depth > 0


def after_strict_commit(infra, action: Callable[..., None]) -> None:
    """Register a memory update to run after the active strict commit."""
    infra._strict_after_commit.append(action)
