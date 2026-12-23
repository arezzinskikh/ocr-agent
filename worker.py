#!/usr/bin/env python3
"""OCR worker process: pulls jobs off the Redis "ocr" queue and runs them (ocr_app/jobs.py).

Run as many of these as you want CPU/VLM throughput for — each is a separate process (and, in
docker-compose, a separate container), so OCR work scales horizontally independent of how many
API replicas are in front of nginx. Requires REDIS_URL to be set.
"""
import os
import sys

if __name__ == "__main__":
    if not os.environ.get("REDIS_URL"):
        sys.exit("REDIS_URL is not set — the worker has no queue to pull jobs from.")
    import redis
    from rq import Worker, Queue

    conn = redis.from_url(os.environ["REDIS_URL"])
    conn.ping()
    print(f"• OCR worker started, listening on queue 'ocr' at {os.environ['REDIS_URL']}")
    Worker([Queue("ocr", connection=conn)], connection=conn).work()
