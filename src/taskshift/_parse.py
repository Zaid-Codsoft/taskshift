"""Parse and resolve source on a worker thread with a large stack.

libcst's parser, its metadata providers and ``ast.parse`` recurse. On a thread
with a small stack (the main thread on Windows gets 1 MB) a deeply nested file
can overflow it and abort the interpreter, which no ``except`` can catch. The
work runs on one long-lived worker thread with a large stack instead, so
Python's own recursion limit is reached first and raises an exception the
caller handles. Reusing the thread keeps the cost per file near zero.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

T = TypeVar("T")

# Tried in order: Windows refuses 256 MB and larger, so stay well below that.
STACK_SIZES = (64 * 1024 * 1024, 16 * 1024 * 1024)
_LOCK = threading.Lock()
_EXECUTOR: ThreadPoolExecutor | None = None
_WORKER_IDENT: int | None = None


def _executor() -> ThreadPoolExecutor | None:
    """The shared worker, created once with a large stack; None if refused."""
    global _EXECUTOR, _WORKER_IDENT
    with _LOCK:
        if _EXECUTOR is not None:
            return _EXECUTOR
        previous = threading.stack_size()
        for size in STACK_SIZES:
            try:
                threading.stack_size(size)
                break
            except (ValueError, RuntimeError):  # the platform refuses this size
                continue
        else:
            return None
        try:
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="taskshift-parse")
            # The thread is created by the first submit, so do that while the
            # large stack size is in force.
            _WORKER_IDENT = executor.submit(threading.get_ident).result()
        finally:
            threading.stack_size(previous)
        _EXECUTOR = executor
        return executor


def run_with_large_stack(fn: Callable[[], T]) -> T:
    """Run ``fn`` on the large-stack worker and return its result.

    Whatever ``fn`` raises is raised again in the calling thread. A call made
    from the worker itself runs directly, so nested use cannot deadlock.
    """
    if threading.get_ident() == _WORKER_IDENT:
        return fn()
    executor = _executor()
    if executor is None:
        return fn()
    return executor.submit(fn).result()
