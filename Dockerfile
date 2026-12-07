FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --system --uid 10001 mailer
USER mailer
ENV EMAIL_SERVICE_HOST=0.0.0.0 \
    EMAIL_SERVICE_PORT=5000 \
    GMAIL_CREDENTIALS_DIR=/app/credentials
EXPOSE 5000
CMD ["python", "app.py"]
