"""Cross-process concurrency limit for NRP ``chat.completions.create`` calls.

Opt-in via ``NRP_LLM_MAX_CONCURRENT`` (default **off**). When enabled, both
experiment runs share ``/tmp/nrp_llm_slots`` so designer workers cannot stampede
NRP. A hard wall-clock timeout always wraps the create so a hung HTTP call
cannot pin a slot forever (the OpenAI client timeout has been observed not to
fire under load).

Environment
-----------
``NRP_LLM_MAX_CONCURRENT``
    Max in-flight creates across all processes. Default ``0`` (disabled).
    Set to ``10`` to enable sharing between dual runs.
``NRP_LLM_MAX_CONCURRENT_PER_PROCESS``
    Optional per-process cap (default: same as global).
``NRP_LLM_SEMAPHORE_DIR``
    Override slot directory (default ``$TMPDIR/nrp_llm_slots``).
``NRP_LLM_SEMAPHORE_TIMEOUT_S``
    Optional acquire timeout in seconds (default: wait indefinitely).
``NRP_LLM_CALL_TIMEOUT_S``
    Hard wall-clock timeout for the create call itself (default ``200``).
"""
from __future__ import annotations

import logging
import os
import random
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, TypeVar

log = logging.getLogger(__name__)

_DEFAULT_LIMIT = 0  # off unless explicitly enabled
_DEFAULT_CALL_TIMEOUT_S = 200.0

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows native Python
    _fcntl = None  # type: ignore[assignment]

_local_sem: threading.BoundedSemaphore | None = None
_local_sem_limit: int | None = None
_local_sem_lock = threading.Lock()
# Reused so timed-out HTTP threads do not spawn unbounded pools.
_call_pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="nrp_llm_call")

T = TypeVar("T")
_delegate_next_timeout = ContextVar("delegate_next_nrp_timeout", default=False)


@contextmanager
def delegate_next_nrp_timeout():
    """Let a recording adapter own the deadline for its next HTTP request."""
    token = _delegate_next_timeout.set(True)
    try:
        yield
    finally:
        _delegate_next_timeout.reset(token)


def nrp_llm_limit() -> int:
    raw = os.environ.get("NRP_LLM_MAX_CONCURRENT", str(_DEFAULT_LIMIT)).strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return _DEFAULT_LIMIT


def nrp_llm_process_limit(global_limit: int) -> int:
    raw = os.environ.get("NRP_LLM_MAX_CONCURRENT_PER_PROCESS", "").strip()
    if not raw:
        return global_limit
    try:
        value = int(raw)
    except ValueError:
        return global_limit
    if value <= 0:
        return global_limit
    return max(1, min(global_limit, value))


def nrp_llm_call_timeout_s() -> float:
    raw = os.environ.get("NRP_LLM_CALL_TIMEOUT_S", str(_DEFAULT_CALL_TIMEOUT_S)).strip()
    try:
        return max(1.0, float(raw))
    except ValueError:
        return _DEFAULT_CALL_TIMEOUT_S


def nrp_llm_slot_dir() -> Path:
    override = os.environ.get("NRP_LLM_SEMAPHORE_DIR", "").strip()
    if override:
        path = Path(override)
    else:
        path = Path(tempfile.gettempdir()) / "nrp_llm_slots"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _local_semaphore(process_limit: int) -> threading.BoundedSemaphore | None:
    if process_limit <= 0:
        return None
    global _local_sem, _local_sem_limit
    with _local_sem_lock:
        if _local_sem is None or _local_sem_limit != process_limit:
            _local_sem = threading.BoundedSemaphore(process_limit)
            _local_sem_limit = process_limit
        return _local_sem


class _HeldSlot:
    __slots__ = ("fd", "path", "exclusive_file")

    def __init__(self, fd: int, path: Path, *, exclusive_file: bool):
        self.fd = fd
        self.path = path
        self.exclusive_file = exclusive_file

    def release(self) -> None:
        fd = self.fd
        if fd is None:
            return
        if not self.exclusive_file and _fcntl is not None:
            try:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass
        self.fd = None  # type: ignore[assignment]
        if self.exclusive_file:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass


def _try_lock_slot(path: Path, *, blocking: bool) -> _HeldSlot | None:
    assert _fcntl is not None
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if blocking:
            deadline = time.monotonic() + 2.0
            while True:
                try:
                    _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        os.close(fd)
                        return None
                    time.sleep(0.05)
        else:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        except OSError:
            pass
        return _HeldSlot(fd, path, exclusive_file=False)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _try_acquire_fcntl(limit: int, directory: Path, *, allow_block: bool) -> _HeldSlot | None:
    order = list(range(limit))
    random.shuffle(order)
    for i in order:
        held = _try_lock_slot(directory / f"slot_{i}.lock", blocking=False)
        if held is not None:
            return held
    if not allow_block:
        return None
    return _try_lock_slot(directory / f"slot_{random.randrange(limit)}.lock", blocking=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _try_acquire_excl(limit: int, directory: Path) -> _HeldSlot | None:
    order = list(range(limit))
    random.shuffle(order)
    for i in order:
        path = directory / f"slot_{i}.lock"
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o644)
            try:
                os.write(fd, f"{os.getpid()}\n".encode())
            except OSError:
                pass
            return _HeldSlot(fd, path, exclusive_file=True)
        except FileExistsError:
            try:
                text = path.read_text(encoding="utf-8", errors="ignore").strip()
                pid = int(text.splitlines()[0])
            except (OSError, ValueError, IndexError):
                continue
            if not _pid_alive(pid):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
    return None


def _acquire_once(limit: int, directory: Path, *, allow_block: bool) -> _HeldSlot | None:
    if _fcntl is not None:
        return _try_acquire_fcntl(limit, directory, allow_block=allow_block)
    return _try_acquire_excl(limit, directory)


@contextmanager
def nrp_llm_slot(*, timeout_s: float | None = None, poll_s: float = 0.5):
    """Hold one shared NRP LLM slot for the duration of a create call."""
    limit = nrp_llm_limit()
    if limit <= 0:
        yield
        return

    if timeout_s is None:
        raw = os.environ.get("NRP_LLM_SEMAPHORE_TIMEOUT_S", "").strip()
        if raw:
            try:
                timeout_s = float(raw)
            except ValueError:
                timeout_s = None

    process_limit = nrp_llm_process_limit(limit)
    local = _local_semaphore(process_limit)
    directory = nrp_llm_slot_dir()
    deadline = None if timeout_s is None else (time.monotonic() + float(timeout_s))
    waited = False
    held: _HeldSlot | None = None
    local_acquired = False

    try:
        if local is not None:
            while True:
                if local.acquire(blocking=False):
                    local_acquired = True
                    break
                if not waited:
                    log.info(
                        "NRP LLM semaphore: waiting for a process-local slot "
                        "(per_process=%s global=%s dir=%s)",
                        process_limit,
                        limit,
                        directory,
                    )
                    waited = True
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"NRP LLM semaphore timed out after {timeout_s}s "
                        f"(per_process={process_limit}, limit={limit})"
                    )
                time.sleep(max(0.05, float(poll_s) * random.uniform(0.8, 1.2)))

        while held is None:
            allow_block = deadline is None or (deadline - time.monotonic()) > 0.05
            held = _acquire_once(limit, directory, allow_block=allow_block)
            if held is not None:
                break
            if not waited:
                log.info(
                    "NRP LLM semaphore: waiting for a free slot (limit=%s dir=%s)",
                    limit,
                    directory,
                )
                waited = True
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"NRP LLM semaphore timed out after {timeout_s}s (limit={limit})"
                )
            time.sleep(max(0.05, float(poll_s) * random.uniform(0.8, 1.2)))
        try:
            yield
        finally:
            if held is not None:
                held.release()
    finally:
        if local_acquired and local is not None:
            local.release()


def run_with_nrp_llm_slot(fn: Callable[[], T], *, call_timeout_s: float | None = None) -> T:
    """Run ``fn`` while holding a shared slot, with a hard wall-clock timeout.

    The OpenAI client's own timeout has been observed not to fire while NRP
    keeps a connection open, which pinned every semaphore slot and stalled both
    runs. ``FuturesTimeoutError`` is raised if ``fn`` exceeds the deadline; the
    slot is released immediately even if the HTTP thread is still winding down.
    """
    if _delegate_next_timeout.get():
        token = _delegate_next_timeout.set(False)
        try:
            return fn()
        finally:
            _delegate_next_timeout.reset(token)

    timeout = nrp_llm_call_timeout_s() if call_timeout_s is None else float(call_timeout_s)
    with nrp_llm_slot():
        fut = _call_pool.submit(fn)
        try:
            return fut.result(timeout=timeout)
        except FuturesTimeoutError as exc:
            # Best-effort cancel; running threads cannot be killed, but the slot
            # is freed so other workers can proceed.
            fut.cancel()
            raise TimeoutError(
                f"NRP LLM call exceeded hard timeout of {timeout:.0f}s"
            ) from exc
