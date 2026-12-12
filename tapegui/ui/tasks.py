"""Run blocking backend calls on a thread pool and report back via Qt signals."""
from __future__ import annotations

import threading
import traceback

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal


class Task(QObject):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(object)
    finished = Signal()        # always emitted last

    def __init__(self, name: str, fn, *args, with_task: bool = False, **kwargs):
        """If with_task is True, fn is called as fn(task, *args, **kwargs) so it
        can call task.report(...) and check task.is_cancelled()."""
        super().__init__()
        self.name = name
        self._fn, self._args, self._kwargs = fn, args, kwargs
        if with_task:
            self._args = (self, *args)
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()

    def is_cancelled(self) -> bool:
        return self._cancel.is_set()

    def report(self, value):
        self.progress.emit(value)

    def _run(self):
        try:
            result = self._fn(*self._args, **self._kwargs)
        except InterruptedError as e:
            self.failed.emit(str(e) or "Cancelled")
        except Exception as e:  # noqa: BLE001 - surface everything in the UI
            traceback.print_exc()
            self.failed.emit(str(e) or e.__class__.__name__)
        else:
            self.done.emit(result)
        finally:
            self.finished.emit()


class _Runnable(QRunnable):
    def __init__(self, task: Task):
        super().__init__()
        self.task = task

    def run(self):
        self.task._run()


class TaskRunner(QObject):
    """Keeps Python references to running tasks so they aren't garbage collected."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(4)
        self._running: set[Task] = set()

    def start(self, task: Task) -> Task:
        self._running.add(task)
        task.finished.connect(lambda t=task: self._running.discard(t))
        self.pool.start(_Runnable(task))
        return task
