# KGEU Pairs Observer Bot

A Telegram bot for KGEU class schedules. It sends the day's schedule at 08:00 Moscow time on class days and reports changes to upcoming classes.

## Run on Linux

1. Install Docker with Docker Compose.
2. Create a bot with [@BotFather](https://t.me/BotFather).
3. Run `cp .env.example .env` in the project directory and set `BOT_TOKEN` in `.env`.
4. Start the bot.

   ```sh
   docker compose up -d --build
   ```

Open the bot in Telegram, send `/start`, and choose your group.

Subscriptions are stored in the `bot_data` Docker volume.
