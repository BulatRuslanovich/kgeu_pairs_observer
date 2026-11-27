FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 --user-group bot \
    && install -d -o bot -g bot /app/data
COPY kgeu_bot ./kgeu_bot
USER bot
CMD ["python", "-m", "kgeu_bot"]
