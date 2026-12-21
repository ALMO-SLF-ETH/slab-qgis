"""Run a piece of work off the GUI thread and hand its result back on the GUI thread.

:func:`task_runner` wraps ``work`` in a :class:`QgsTask`, so it shows in QGIS's task manager and
QGIS stays responsive while it runs. ``done(result, error)`` is called on the GUI thread once the
task has finished: exactly one of ``result``/``error`` is meaningful. Pages take a :data:`Runner`
argument so tests can pass a synchronous stand-in.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from qgis.core import QgsApplication, QgsTask

#: Runs ``work`` off the GUI thread and calls ``done(result, error)`` on the GUI thread.
Runner = Callable[[str, Callable[[], Any], Callable[[Any, Exception | None], None]], None]


class _CallableTask(QgsTask):
    def __init__(self, title: str, work: Callable[[], Any], done: Callable[..., None]) -> None:
        super().__init__(title, QgsTask.Flag.CanCancel)
        self._work, self._done = work, done
        self._result: Any = None
        self._error: Exception | None = None

    def run(self) -> bool:
        try:
            self._result = self._work()
        except Exception as exc:  # reported in finished(), on the GUI thread
            self._error = exc
            return False
        return True

    def finished(self, _ok: bool) -> None:
        self._done(self._result, self._error)


_running: set[QgsTask] = set()  # keep Python references until QGIS has finished each task


def task_runner(title: str, work: Callable[[], Any], done: Callable[..., None]) -> None:
    def finish(result: Any, error: Exception | None) -> None:
        _running.discard(task)
        done(result, error)

    task = _CallableTask(title, work, finish)
    _running.add(task)
    QgsApplication.taskManager().addTask(task)


def run_now(_title: str, work: Callable[[], Any], done: Callable[..., None]) -> None:
    """A synchronous :data:`Runner`: runs ``work`` at once on the calling thread (for tests)."""
    try:
        result, error = work(), None
    except Exception as exc:
        result, error = None, exc
    done(result, error)


__all__ = ["Runner", "run_now", "task_runner"]
