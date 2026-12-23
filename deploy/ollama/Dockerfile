FROM ollama/ollama:latest
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
# Models live on an Azure Files share mounted at /models, so a cold start loads them instead of downloading them.
ENV OLLAMA_MODELS=/models OLLAMA_HOST=0.0.0.0:11434 OLLAMA_KEEP_ALIVE=30m
ENTRYPOINT ["/entrypoint.sh"]
