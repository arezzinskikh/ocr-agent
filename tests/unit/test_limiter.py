"""Unit tests for ocr_app.limiter — admission control around the shared Ollama bottleneck.

These exercise the in-process (no Redis) fallback path only; the Redis-backed path is covered
by tests/e2e/test_queue_redis.py, which is skipped when no Redis is reachable.
"""
import threading
import time

import pytest

from ocr_app import limiter


@pytest.fixture(autouse=True)
def no_redis(monkeypatch):
    monkeypatch.setattr(limiter, "REDIS_URL", None)
    monkeypatch.setattr(limiter, "_local_counts", {})
    yield


def test_slot_allows_up_to_the_cap():
    with limiter.slot(max_concurrent=2):
        with limiter.slot(max_concurrent=2):
            pass  # two concurrent slots granted, no Full raised


def test_slot_raises_full_past_the_cap():
    with limiter.slot(max_concurrent=1):
        with pytest.raises(limiter.Full):
            with limiter.slot(max_concurrent=1):
                pass


def test_slot_is_released_after_the_with_block():
    with limiter.slot(max_concurrent=1):
        pass
    with limiter.slot(max_concurrent=1):  # the first slot was freed; this must not raise
        pass


def test_slot_is_released_even_if_the_body_raises():
    with pytest.raises(ZeroDivisionError):
        with limiter.slot(max_concurrent=1):
            1 / 0
    with limiter.slot(max_concurrent=1):  # still released despite the exception
        pass


def test_slot_under_real_concurrent_threads():
    cap = 3
    in_flight = {"n": 0, "max_seen": 0}
    lock = threading.Lock()
    rejected = []

    def worker():
        try:
            with limiter.slot(max_concurrent=cap):
                with lock:
                    in_flight["n"] += 1
                    in_flight["max_seen"] = max(in_flight["max_seen"], in_flight["n"])
                time.sleep(0.05)
                with lock:
                    in_flight["n"] -= 1
        except limiter.Full:
            rejected.append(1)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert in_flight["max_seen"] <= cap  # the cap was never exceeded, even under real contention
    assert len(rejected) == 10 - cap  # exactly the overflow was turned away


def test_different_names_have_independent_pools():
    """A busy "ask" pool must not block an unrelated per-API-key pool, and vice versa."""
    with limiter.slot(name="ask", max_concurrent=1):
        with limiter.slot(name="api:customer-a", max_concurrent=1):
            pass  # different name: must not raise Full even though "ask" is at capacity


def test_same_name_different_keys_are_independent_callers():
    with limiter.slot(name="api:customer-a", max_concurrent=1):
        with pytest.raises(limiter.Full):
            with limiter.slot(name="api:customer-a", max_concurrent=1):
                pass
        with limiter.slot(name="api:customer-b", max_concurrent=1):
            pass  # a different API key's pool is unaffected by customer-a's saturation
