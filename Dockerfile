FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY firstresponder ./firstresponder
RUN useradd --create-home app
USER app
ENV FIRSTRESPONDER_CONFIG=/config/firstresponder.yaml
# Socket Mode: no ports to expose. Run exactly one replica.
CMD ["python", "-m", "firstresponder"]
