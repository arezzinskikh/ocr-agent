#!/bin/sh
# Start the server, pull the models only if they are not on the share yet, then stay in the foreground.
set -eu
ollama serve &
pid=$!
for _ in $(seq 1 60); do ollama list >/dev/null 2>&1 && break; sleep 1; done
for m in ${OLLAMA_PRELOAD:-qwen3.5:4b}; do
  if ! ollama show "$m" >/dev/null 2>&1; then echo "pulling $m"; ollama pull "$m"; fi
done
wait "$pid"
