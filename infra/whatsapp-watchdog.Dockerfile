FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY whatsapp_watchdog.py .
CMD ["python3", "whatsapp_watchdog.py", "--loop"]
