FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

RUN addgroup --system --gid 1000 appuser && \
    adduser --system --uid 1000 --home /home/appuser --ingroup appuser appuser && \
    chown -R appuser:appuser /app

COPY app.py ./

USER appuser

EXPOSE 8000

CMD ["python", "app.py"]
