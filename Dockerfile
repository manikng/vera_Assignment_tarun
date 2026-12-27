FROM python:3.12-slim
WORKDIR /app
RUN useradd --create-home --shell /usr/sbin/nologin appuser
COPY bot.py llm_client.py vera_server.py engagement_selector.py conversation_engine.py auto_reply_gate.py intent_router.py ./
USER appuser
ENV HOST=0.0.0.0 PORT=8080 PYTHONUNBUFFERED=1
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/v1/healthz', timeout=3).read()"
CMD ["python", "vera_server.py"]
