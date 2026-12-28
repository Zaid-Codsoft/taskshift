"""Parse and resolve source on a worker thread with a large stack.

libcst's parser and its metadata providers recurse. On a thread with a small
stack (the main thread on Windows gets 1 MB) a deeply nested file can overflow
it and abort the interpreter, which no ``except`` can catch. The work runs on a
worker thread with a large stack instead, so Python's own recursion limit is
reached first and raises an exception the caller handles.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar("T")

# Tried in order: Windows refuses 256 MB and larger, so stay well below that.
STACK_SIZES = (64 * 1024 * 1024, 16 * 1024 * 1024)
_LOCK = threading.Lock()


def run_with_large_stack(fn: Callable[[], T]) -> T:
    """Run ``fn`` on a thread with a large stack and return its result.

    Whatever ``fn`` raises is raised again in the calling thread.
    """
    result: dict[str, Any] = {}

    def target() -> None:
        try:
            result["value"] = fn()
        except BaseException as exc:  # re-raised in the calling thread
            result["error"] = exc

    with _LOCK:
        previous = threading.stack_size()
        for size in STACK_SIZES:
            try:
                threading.stack_size(size)
                break
            except (ValueError, RuntimeError):  # the platform refuses this size
                continue
        else:
            return fn()
        try:
            worker = threading.Thread(target=target, name="taskshift-parse", daemon=True)
            worker.start()
        finally:
            threading.stack_size(previous)
    worker.join()
    if "error" in result:
        raise result["error"]
    value: T = result["value"]
    return value
