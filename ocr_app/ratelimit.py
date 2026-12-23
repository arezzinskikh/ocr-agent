"""Fixed-window request counters (e.g. "6 trial uploads per IP per hour").

Complements limiter.py, which caps *concurrent* requests. With REDIS_URL set the counters are
shared by every API replica; without it they live in this process (fine for a single server).
"""
import os
import threading
import time

REDIS_URL = os.environ.get("REDIS_URL")
_lock = threading.Lock()
_local = {}  # key -> (window_start, count)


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


def hit(key, limit, window_s):
    """Count one event for `key`. True while within `limit` events per `window_s`, False once over."""
    r = _redis()
    if r is not None:
        k = f"ocr:rl:{key}:{int(time.time() // window_s)}"
        n = r.incr(k)
        if n == 1:
            r.expire(k, int(window_s) * 2)
        return n <= limit
    now = time.time()
    with _lock:
        start, count = _local.get(key, (now, 0))
        if now - start >= window_s:
            start, count = now, 0
        count += 1
        _local[key] = (start, count)
        if len(_local) > 20000:  # keep memory bounded under a flood of distinct keys
            for k in [k for k, (s, _) in _local.items() if now - s >= window_s]:
                _local.pop(k, None)
        return count <= limit


def reset():
    """Test helper."""
    with _lock:
        _local.clear()
