"""Cross-process NRP LLM semaphore."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from workflow_controller.nrp_llm_semaphore import nrp_llm_slot, run_with_nrp_llm_slot


@pytest.fixture()
def slot_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NRP_LLM_SEMAPHORE_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("NRP_LLM_MAX_CONCURRENT", "2")
    monkeypatch.setenv("NRP_LLM_MAX_CONCURRENT_PER_PROCESS", "2")
    monkeypatch.delenv("NRP_LLM_SEMAPHORE_TIMEOUT_S", raising=False)
    return tmp_path / "slots"


def test_disabled_limit_is_noop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("NRP_LLM_MAX_CONCURRENT", "0")
    monkeypatch.setenv("NRP_LLM_SEMAPHORE_DIR", str(tmp_path / "slots"))
    with nrp_llm_slot():
        pass


def test_slots_cap_concurrent_holders(slot_env: Path):
    held = 0
    max_held = 0
    lock = threading.Lock()
    release_gate = threading.Event()
    acquired_third = threading.Event()

    def holder():
        nonlocal held, max_held
        with nrp_llm_slot():
            with lock:
                held += 1
                max_held = max(max_held, held)
            release_gate.wait(timeout=5)
            with lock:
                held -= 1

    def waiter():
        try:
            with nrp_llm_slot(timeout_s=0.3):
                acquired_third.set()
        except TimeoutError:
            pass

    h1 = threading.Thread(target=holder)
    h2 = threading.Thread(target=holder)
    w = threading.Thread(target=waiter)
    h1.start()
    h2.start()
    time.sleep(0.05)
    w.start()
    w.join(timeout=2)
    assert not acquired_third.is_set()
    assert max_held <= 2
    release_gate.set()
    h1.join(timeout=2)
    h2.join(timeout=2)
    with nrp_llm_slot(timeout_s=1.0):
        pass


def test_timeout_raises(slot_env: Path):
    gate = threading.Event()

    def hold_both():
        with nrp_llm_slot():
            with nrp_llm_slot():
                gate.wait(timeout=5)

    t = threading.Thread(target=hold_both)
    t.start()
    time.sleep(0.05)
    with pytest.raises(TimeoutError):
        with nrp_llm_slot(timeout_s=0.2):
            pass
    gate.set()
    t.join(timeout=2)


def test_hard_call_timeout_releases(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("NRP_LLM_MAX_CONCURRENT", "1")
    monkeypatch.setenv("NRP_LLM_SEMAPHORE_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("NRP_LLM_CALL_TIMEOUT_S", "0.2")

    with pytest.raises(TimeoutError, match="hard timeout"):
        run_with_nrp_llm_slot(lambda: time.sleep(2.0))

    # Slot must be free for the next caller.
    assert run_with_nrp_llm_slot(lambda: 42) == 42
