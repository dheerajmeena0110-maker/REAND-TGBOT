RENDER DEPLOY SETUP

1. Upload 13bot.py, requirements.txt and render.yaml to a GitHub repository.
2. In Render, choose New > Blueprint and connect that repository.
3. Render will read render.yaml and create a Python background worker.
4. In Render Environment, set BOT_TOKENS to your valid Telegram bot token(s), comma-separated.
5. Set MASTER_ID to your Telegram numeric user ID and deploy.

Important:
- This is a Background Worker and requires a paid Render worker plan; Render's free web service is not suitable for a continuously running polling bot.
- The Python file contains hardcoded bot tokens. Remove the fallback TOKENS list and use BOT_TOKENS environment variable only. Revoke/regenerate any exposed tokens in BotFather.
- Persistent JSON files on Render may not survive redeploy/restart unless persistent disk is configured.
- Keep bot tokens and MASTER_KEY private.
