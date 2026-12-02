# Pinterest Sticker Bot

Flask + Telegram webhook deployment for Vercel.

## Environment variables

- BOT_TOKEN — Telegram bot token
- WEBHOOK_SECRET — optional secret used for Telegram webhook verification

The bot searches Pinterest, downloads up to 120 images, converts them to 512x512 WebP, and creates a Telegram sticker pack.

## Webhook

After deployment, set Telegram webhook to:

`https://YOUR-VERCEL-DOMAIN/api/webhook`

with the same `WEBHOOK_SECRET` value.


Webhook endpoint: `/api/webhook`.
