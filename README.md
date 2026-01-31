# Telegram Aggregator

Aggregate posts from selected Telegram channels into your own channel using [Telethon](https://docs.telethon.dev/) (user account, not bot). Suitable for crypto news, community digests, or any channel aggregation.

## Features

- **Multi-source forwarding**: Monitor several channels and forward new posts to one target channel.
- **Event + polling**: Uses Telethon events where available; falls back to polling for large/public channels that don't emit events.
- **Filtering**: Optional keyword whitelist, blacklist words, skip replies/polls/service messages.
- **Daily limit**: Optional cap on forwards per day (or unlimited).
- **Deduplication**: Each message is forwarded at most once (event handler and poller share state).
- **Flood handling**: Automatic retry with backoff on Telegram rate limits.
- **Logging**: File and console logs; optional delay between forwards.

## Requirements

- Python 3.10+
- [Telethon](https://docs.telethon.dev/) and [python-dotenv](https://pypi.org/project/python-dotenv/)

## Installation

1. Clone the repository:
   ```bash
   git clone https://github.com/YOUR_USERNAME/telegram-aggregator.git
   cd telegram-aggregator
   ```

2. Create a virtual environment (recommended):
   ```bash
   python3 -m venv venv
   source venv/bin/activate   # Windows: venv\Scripts\activate
   ```

3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

4. Copy the example config and fill in your values:
   ```bash
   cp .env.example .env
   # Edit .env with your API credentials and channels
   ```

## Environment variables

| Variable | Required | Description |
|----------|----------|-------------|
| `API_ID` | Yes | Telegram API ID from [my.telegram.org](https://my.telegram.org/apps) |
| `API_HASH` | Yes | Telegram API hash from the same page |
| `TARGET_CHANNEL` | Yes | Target channel username (e.g. `@mychannel`) or ID |
| `SOURCE_CHANNELS` | Yes | Comma-separated source channel usernames or IDs |
| `PHONE` | No | Phone number (Telethon will prompt if omitted) |
| `SESSION_NAME` | No | Session file name (default: `tg_forwarder_session`) |
| `KEYWORDS` | No | Comma-separated whitelist; empty = forward all (that pass other filters) |
| `BLACKLIST_WORDS` | No | Comma-separated words to skip in messages |
| `DAILY_LIMIT` | No | Max forwards per day; `0` = no limit |
| `DELAY_SECONDS` | No | Delay before each forward (default: `0`) |
| `LOG_FILE` | No | Log file path (default: `forwarder.log`) |
| `POSTS_COUNTER_FILE` | No | JSON file for daily count (default: `posts_per_day.json`) |
| `POLL_INTERVAL_SECONDS` | No | Polling interval for channels without events (default: `30`) |

## Running

After `pip install -r requirements.txt` and copying `.env.example` to `.env` with your real `API_ID` and `API_HASH`:

```bash
python3 tg_forwarder.py
```

On first run you will be asked for your phone number and the login code sent by Telegram. The session is saved (e.g. `tg_forwarder_session.session`) so you don’t need to log in again.

## Example configuration

Using `.env` (recommended):

```env
API_ID=YOUR_API_ID
API_HASH=YOUR_API_HASH
TARGET_CHANNEL=@your_channel
SOURCE_CHANNELS=@channel1,@channel2,@channel3
DAILY_LIMIT=0
KEYWORDS=
BLACKLIST_WORDS=sponsored,ad,scam
```

See `.env.example` for all options. The file `config.example.json` documents the same structure for reference; the app reads only from `.env`.

## Security

- **Never commit secrets.** Do not commit `.env`, `*.session`, or any file containing API keys, API hashes, or session data.
- `.gitignore` is set to exclude `.env`, `*.session`, `logs/`, and similar. Keep it that way.
- Use `cp .env.example .env` and edit `.env` locally; never push `.env`.
- If `.env` was ever committed, remove it from the repo (but keep locally): `git rm --cached .env`.
- On a server, restrict permissions: `chmod 600 .env` and `chmod 600 *.session`.

## Project structure

```
telegram-aggregator/
├── tg_forwarder.py      # Main script
├── .env.example        # Example env config (safe to commit)
├── requirements.txt
├── README.md
├── GET_API_CREDENTIALS.md   # How to get API_ID / API_HASH
├── TROUBLESHOOTING.md
└── CHANNEL_MESSAGES_FIX.md  # Notes on events vs polling
```

## License

MIT.
