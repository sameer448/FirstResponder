FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY firstresponder ./firstresponder
COPY slack_manifest.yaml ./
# /config: settings, workflows and .env (bind-mounted, written by setup and the web UI).
# /data: the SQLite database (a named volume). Both owned by the app user.
RUN useradd --create-home --uid 1000 app && mkdir -p /config /data && chown app:app /config /data
USER app
ENV FIRSTRESPONDER_CONFIG=/config/firstresponder.yaml \
    FIRSTRESPONDER_IN_DOCKER=1 \
    PYTHONUNBUFFERED=1
VOLUME /data
# Slack uses Socket Mode (outbound only). 8080 is the web UI / API. Run exactly one replica.
EXPOSE 8080
CMD ["python", "-m", "firstresponder"]
