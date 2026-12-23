"""Runs inside a worker process (see worker.py), pulled off the Redis "ocr" queue by RQ.

Does the same work server.py used to do inline, via the shared ocr_app.pipeline module, and
reports progress back to the API process that is holding the client's streaming connection open,
over a Redis pub/sub channel. The uploaded source file lives on a volume shared with the API
containers (ocr_app/queue.py wrote it there before enqueuing).
"""
import json, os
from pathlib import Path


def run_ocr_job(src_path, name, model, langs, conf, mode, channel):
    import redis
    from . import pipeline

    r = redis.from_url(os.environ["REDIS_URL"])

    def emit(**ev):
        r.publish(channel, json.dumps(ev, ensure_ascii=False))

    try:
        result = pipeline.process_ocr(Path(src_path), name, model, langs, conf, mode, emit)
        emit(event="__done__", result=result)
    except Exception as e:
        emit(event="__error__", error=f"{type(e).__name__}: {e}")
    finally:
        Path(src_path).unlink(missing_ok=True)
