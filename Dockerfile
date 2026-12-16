FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY bot.py main art.py bot_config.py telegram_api.py config.example.json ./
COPY data/ /opt/emoji-bot-data/
ENV EMOJI_BOT_DATA_DIR=/opt/emoji-bot-data
ENV EMOJI_BOT_STATE=/app/state/drafts.json
ENV PYTHONUNBUFFERED=1
RUN mkdir -p /app/state && python -c "from art import Catalog; catalog=Catalog(); assert len(catalog.entries)==200; catalog.tile(next(iter(catalog.entries)),32)"
CMD ["python", "main"]
