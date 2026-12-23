"""Hands an OCR job either to this process (dev mode, no infra) or to a pool of worker
processes over Redis/RQ (production mode), without the caller (server.py) needing to know which.

Dev mode: OCR work runs inline, in the HTTP request's own thread, exactly like the original
single-process version of this app. Zero extra infrastructure.

Production mode (REDIS_URL set and reachable): the uploaded file is written to a shared volume,
a job is enqueued on Redis, and any number of worker containers (ocr_app/jobs.py, run via
worker.py) pull jobs off that queue and do the actual CPU/VLM-heavy work — so OCR throughput
scales with the number of worker replicas, independent of how many API replicas are in front of
nginx. Progress events are relayed back to the API process (and from there, streamed to the
client) over a Redis pub/sub channel created per job.
"""
import json, os, tempfile, time, uuid
from pathlib import Path

from . import pipeline

REDIS_URL = os.environ.get("REDIS_URL")
UPLOADS = Path(os.environ.get("OCR_UPLOADS_DIR", Path(__file__).resolve().parent.parent / ".uploads"))


def _redis():
    if not REDIS_URL:
        return None
    try:
        import redis
        r = redis.from_url(REDIS_URL, socket_connect_timeout=2)
        r.ping()
        return r
    except Exception:
        return None


def submit_ocr(data, ext, name, model, langs, conf, mode, emit, job_timeout=600):
    """Returns the result dict (see pipeline.process_ocr), or raises."""
    r = _redis()
    if r is None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / f"src{ext}"
            src.write_bytes(data)
            return pipeline.process_ocr(src, name, model, langs, conf, mode, emit)
    return _submit_queued(r, data, ext, name, model, langs, conf, mode, emit, job_timeout)


def _submit_queued(r, data, ext, name, model, langs, conf, mode, emit, job_timeout):
    from rq import Queue
    from rq.job import Job

    UPLOADS.mkdir(parents=True, exist_ok=True)
    job_id = uuid.uuid4().hex
    src = UPLOADS / f"{job_id}{ext}"
    src.write_bytes(data)
    channel = f"ocr-events:{job_id}"

    pubsub = r.pubsub()
    pubsub.subscribe(channel)
    pubsub.get_message(timeout=1)  # drain the subscribe-confirmation message

    q = Queue("ocr", connection=r)
    job = q.enqueue("ocr_app.jobs.run_ocr_job", str(src), name, model, langs, conf, mode, channel,
                     job_timeout=job_timeout, result_ttl=3600, failure_ttl=3600)

    deadline = time.time() + job_timeout
    try:
        while time.time() < deadline:
            msg = pubsub.get_message(timeout=2)
            if msg and msg["type"] == "message":
                ev = json.loads(msg["data"])
                kind = ev.pop("event")
                if kind == "__done__":
                    return ev["result"]
                if kind == "__error__":
                    raise RuntimeError(ev.get("error", "OCR job failed"))
                emit(event=kind, **ev)
                continue
            j = Job.fetch(job.id, connection=r)  # no message right now; did the worker die quietly?
            if j.is_failed:
                raise RuntimeError(str(j.exc_info or "OCR job failed"))
        raise TimeoutError("OCR job timed out")
    finally:
        pubsub.close()
