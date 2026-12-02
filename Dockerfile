FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY firstresponder ./firstresponder
RUN useradd --create-home app
USER app
ENV FIRSTRESPONDER_CONFIG=/config/firstresponder.yaml
# Slack uses Socket Mode (outbound only). 8080 is the optional web UI / API. Run exactly one replica.
EXPOSE 8080
CMD ["python", "-m", "firstresponder"]
