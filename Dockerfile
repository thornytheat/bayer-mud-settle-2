FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

COPY pyproject.toml requirements.txt README.md ./
COPY config ./config
COPY src ./src
COPY tests ./tests

RUN mkdir -p /data

EXPOSE 8080

CMD ["python3", "-m", "bayer_mud_settle", "serve", "--host", "0.0.0.0", "--port", "8080", "--db", "/data/bayer_mud.sqlite"]
