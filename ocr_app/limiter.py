"""Admission control: caps how many requests of a given kind can be in flight at once.

Originally just for "/api/ask" (Ollama runs on a single GPU/CPU and does not meaningfully
parallelize generation, so letting every API replica forward every request straight through
just queues them invisibly inside Ollama). Now also used per-API-key by the public REST API
(api_server.py), so one caller can't starve every other caller's share of OCR throughput.

Returning 429 immediately once a cap is hit is cheap, predictable, and lets a client/load
balancer retry or back off instead of piling up.

With REDIS_URL set, each named pool's cap is shared across every API replica (a Redis-backed
counter); without it, it's a per-process in-memory counter, so a single `python3 server.py`
with no infra still behaves sensibly (and matches this app's original single-process footprint).
"""
import os, threading
import contextlib

MAX_CONCURRENT_ASK = int(os.environ.get("OLLAMA_MAX_CONCURRENCY", 2))
API_MAX_CONCURRENT_PER_KEY = int(os.environ.get("API_MAX_CONCURRENCY_PER_KEY", 3))
REDIS_URL = os.environ.get("REDIS_URL")
_KEY_PREFIX = "ocr:inflight"
_LOCAL_LOCK = threading.Lock()
_local_counts = {}  # name -> int


def _redis():
    if not REDIS_URL:
        return None
    try:
        import redis
        r = redis.from_url(REDIS_URL, socket_connect_timeout=1)
        r.ping()
        return r
    except Exception:
        return None


class Full(Exception):
    """Raised by slot() when the named pool's concurrency cap is already reached."""


@contextlib.contextmanager
def slot(name="ask", max_concurrent=None, timeout=0.2):
    """Reserve one of `name`'s limited slots for the duration of the `with` block; raises Full
    immediately if none is free (never blocks the caller for long — callers should answer with
    HTTP 429 rather than pile up requests behind a lock). Separate names get separate pools —
    e.g. "ask" (shared cap on Ollama) vs. "api:<key name>" (per-API-key cap) never compete with
    each other."""
    cap = max_concurrent or MAX_CONCURRENT_ASK
    redis_key = f"{_KEY_PREFIX}:{name}"
    r = _redis()
    if r is not None:
        n = r.incr(redis_key)
        r.expire(redis_key, 600)  # safety net: never stuck above 0 if a process is killed mid-request
        if n > cap:
            r.decr(redis_key)
            raise Full(f"{cap} concurrent requests already in flight for '{name}'")
        try:
            yield
        finally:
            r.decr(redis_key)
        return

    with _LOCAL_LOCK:
        if _local_counts.get(name, 0) >= cap:
            raise Full(f"{cap} concurrent requests already in flight for '{name}'")
        _local_counts[name] = _local_counts.get(name, 0) + 1
    try:
        yield
    finally:
        with _LOCAL_LOCK:
            _local_counts[name] -= 1
