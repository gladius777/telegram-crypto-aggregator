#!/usr/bin/env python3
"""
Telegram Forwarder – Production-ready forwarder for crypto news channels.

Forwards posts from selected Telegram channels into your own channel using Telethon.
Features: keyword filtering, blacklist, daily limits, flood wait handling, logging.

Author: Production-ready Telegram aggregator
License: MIT
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon import errors
from telethon.tl.types import MessageService, Message, Channel


# =============================================================================
# CONFIGURATION
# =============================================================================

# Load environment variables from .env file
load_dotenv()

# --- Secrets (from .env) ---
API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")
TARGET_CHANNEL = os.environ.get("TARGET_CHANNEL", "").strip()
SESSION_NAME = os.getenv("SESSION_NAME", "tg_forwarder_session")

# --- Config Section ---
def _split_list(val: str) -> list[str]:
    """Split comma-separated string into list, trimming whitespace."""
    return [x.strip() for x in (val or "").split(",") if x.strip()]

SOURCE_CHANNELS: list[str] = _split_list(os.getenv("SOURCE_CHANNELS", ""))
KEYWORDS: list[str] = _split_list(os.getenv("KEYWORDS", ""))  # Optional whitelist
# Support both BLACKLIST and BLACKLIST_WORDS for compatibility
BLACKLIST_WORDS: list[str] = _split_list(os.getenv("BLACKLIST", "") or os.getenv("BLACKLIST_WORDS", ""))
# Support both DAILY_LIMIT and MAX_POSTS_PER_DAY for compatibility
# 0 or empty = no limit
_raw_limit = os.getenv("DAILY_LIMIT", "") or os.getenv("MAX_POSTS_PER_DAY", "0") or "0"
MAX_POSTS_PER_DAY = int(_raw_limit) if _raw_limit.strip() else 0
DELAY_SECONDS = float(os.getenv("DELAY_SECONDS", "0"))  # Optional delay before forwarding
LOG_FILE = os.getenv("LOG_FILE", "forwarder.log")
POSTS_COUNTER_FILE = os.getenv("POSTS_COUNTER_FILE", "posts_per_day.json")
# How often to poll channels that don't emit events (seconds)
POLL_INTERVAL_SECONDS = float(os.getenv("POLL_INTERVAL_SECONDS", "30"))

# =============================================================================
# LOGGING SETUP
# =============================================================================

# Ensure log directory exists
log_path = Path(LOG_FILE)
log_path.parent.mkdir(parents=True, exist_ok=True)

# File handler for persistent logging
_file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
_file_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
)
_file_handler.setLevel(logging.INFO)

# Console handler for real-time output
_console_handler = logging.StreamHandler(sys.stdout)
_console_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
)
_console_handler.setLevel(logging.INFO)

# Configure root logger
logger = logging.getLogger("tg_forwarder")
logger.setLevel(logging.INFO)
logger.addHandler(_file_handler)
logger.addHandler(_console_handler)

# =============================================================================
# POSTS COUNTER (Daily Limit Tracking)
# =============================================================================

def _load_posts_per_day() -> dict[str, int]:
    """Load daily post counter from JSON file."""
    p = Path(POSTS_COUNTER_FILE)
    if not p.exists():
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("Could not load posts counter: %s", e)
        return {}


def _save_posts_per_day(data: dict[str, int]) -> None:
    """Save daily post counter to JSON file."""
    try:
        with open(POSTS_COUNTER_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except OSError as e:
        logger.warning("Could not save posts counter: %s", e)


def _today_key() -> str:
    """Get today's date as ISO string (YYYY-MM-DD)."""
    return date.today().isoformat()


def _increment_posts_today() -> None:
    """Increment today's forwarded-post count."""
    data = _load_posts_per_day()
    key = _today_key()
    data[key] = data.get(key, 0) + 1
    _save_posts_per_day(data)


def _get_posts_today() -> int:
    """Get number of posts forwarded today."""
    return _load_posts_per_day().get(_today_key(), 0)


# =============================================================================
# MESSAGE FILTERING LOGIC
# =============================================================================

def _extract_message_text(msg: Message) -> str:
    """Extract searchable text from message (text + caption)."""
    text = getattr(msg, "text", None) or getattr(msg, "message", None) or ""
    return (text or "").strip()


def _is_sponsored_or_ad(msg: Message) -> bool:
    """
    Check if message is sponsored/ad.
    
    Criteria:
    - Service messages (e.g., channel actions)
    - Messages with sponsored flags (if available)
    """
    if isinstance(msg, MessageService):
        return True
    # Check for sponsored attribute if available
    if hasattr(msg, "sponsored") and msg.sponsored:
        return True
    return False


def _contains_blacklist_words(text: str) -> bool:
    """Check if message contains any blacklisted words."""
    if not BLACKLIST_WORDS:
        return False
    text_lower = text.lower()
    return any(word.lower() in text_lower for word in BLACKLIST_WORDS)


def _matches_keywords(text: str) -> bool:
    """
    Check if message matches keyword whitelist.
    
    Returns True if KEYWORDS is empty (no filter) or if message contains
    at least one keyword.
    """
    if not KEYWORDS:
        return True  # No keyword filter
    text_lower = text.lower()
    return any(keyword.lower() in text_lower for keyword in KEYWORDS)


def _should_forward_message(msg: Message) -> tuple[bool, str]:
    """
    Determine if message should be forwarded.
    
    Returns:
        (should_forward: bool, reason: str)
    """
    # Ignore service messages
    if isinstance(msg, MessageService):
        return False, "service message"
    
    # Ignore replies (but be lenient for channels - some channels set reply_to
    # even for regular posts, so we check if it's actually a reply to another message)
    if msg.reply_to:
        # For channels, reply_to might be set but not be a real reply
        # Check if peer_id is a channel and if reply_to.reply_to_msg_id exists
        # If it's a channel message with reply_to, it's likely a real reply
        # But we'll be more lenient - only skip if reply_to has a message ID
        if hasattr(msg.reply_to, 'reply_to_msg_id') and msg.reply_to.reply_to_msg_id:
            return False, "reply"
        # If reply_to exists but no message ID, it might be a false positive
        # Log it but don't skip (this handles edge cases in channels)
    
    # Ignore polls
    if msg.poll:
        return False, "poll"
    
    # Check for sponsored/ad content
    if _is_sponsored_or_ad(msg):
        return False, "sponsored/ad"
    
    # Extract text for filtering
    text = _extract_message_text(msg)
    
    # Check blacklist
    if _contains_blacklist_words(text):
        return False, "blacklist word detected"
    
    # Check keyword whitelist (if configured)
    if not _matches_keywords(text):
        return False, "no keyword match"
    
    # Check daily limit (skip if MAX_POSTS_PER_DAY <= 0)
    if MAX_POSTS_PER_DAY > 0 and _get_posts_today() >= MAX_POSTS_PER_DAY:
        return False, f"max posts per day reached ({MAX_POSTS_PER_DAY})"
    
    return True, ""


# =============================================================================
# FORWARDING LOGIC
# =============================================================================

# Lock to prevent concurrent forwarding
_handler_lock = asyncio.Lock()

# Track (chat_id, msg_id) already forwarded so event handler + poller don't double-forward
_forwarded_msg_ids: set[tuple[int, int]] = set()
_MAX_FORWARDED_CACHE = 2000


def _normalize_chat_id(chat_id: int) -> int:
    """Normalize channel/chat id so event handler and poller use the same key."""
    cid = int(chat_id)
    if cid > 0 and cid < 2000000000:
        return -1000000000000 - cid
    return cid


def _already_forwarded(chat_id: int, msg_id: int) -> bool:
    key = (_normalize_chat_id(chat_id), msg_id)
    return key in _forwarded_msg_ids


def _mark_forwarded(chat_id: int, msg_id: int) -> None:
    global _forwarded_msg_ids
    key = (_normalize_chat_id(chat_id), msg_id)
    _forwarded_msg_ids.add(key)
    if len(_forwarded_msg_ids) > _MAX_FORWARDED_CACHE:
        _forwarded_msg_ids.clear()


async def _forward_message_with_retry(
    client: TelegramClient,
    msg: Message,
    target_entity,
    max_retries: int = 5
) -> bool:
    """
    Forward message to target channel with retry logic.
    
    Handles FloodWait errors gracefully by waiting the required time.
    Returns True on success, False on failure.
    """
    target_name = getattr(target_entity, "title", str(target_entity)) or str(target_entity)
    
    for attempt in range(max_retries):
        try:
            logger.info("🔄 Attempting to forward (attempt %d/%d)...", attempt + 1, max_retries)
            logger.info("   Target: %s (ID: %s)", target_name, getattr(target_entity, "id", "unknown"))
            logger.info("   Source message ID: %d", msg.id)
            
            # Optional delay before forwarding
            if DELAY_SECONDS > 0:
                logger.info("   Waiting %.1f seconds before forwarding...", DELAY_SECONDS)
                await asyncio.sleep(DELAY_SECONDS)
            
            # Forward the message
            logger.info("   Calling forward_messages...")
            result = await client.forward_messages(
                entity=target_entity,
                messages=[msg.id],
                from_peer=msg.peer_id
            )
            
            logger.info("✅ Forward successful! Result: %s", result)
            return True
            
        except errors.FloodWaitError as e:
            wait_time = e.seconds
            logger.warning(
                "⏳ FloodWait: %d seconds (attempt %d/%d). Waiting...",
                wait_time, attempt + 1, max_retries
            )
            await asyncio.sleep(wait_time)
            # Retry after waiting
            
        except errors.ChatWriteForbiddenError as e:
            logger.error("❌ PERMISSION DENIED: Cannot write to target channel '%s'", target_name)
            logger.error("   Error: %s", e)
            logger.error("   Make sure:")
            logger.error("   1. You are an admin of the target channel")
            logger.error("   2. You have permission to post messages")
            logger.error("   3. The channel is not read-only")
            return False
            
        except errors.PeerIdInvalidError as e:
            logger.error("❌ INVALID TARGET: Target channel '%s' is invalid", target_name)
            logger.error("   Error: %s", e)
            logger.error("   Check TARGET_CHANNEL in .env file")
            return False
            
        except errors.RPCError as e:
            error_code = getattr(e, "code", "unknown")
            error_message = str(e)
            logger.error("❌ RPC error during forward (attempt %d/%d)", attempt + 1, max_retries)
            logger.error("   Error code: %s", error_code)
            logger.error("   Error message: %s", error_message)
            
            # Don't retry on certain errors
            if error_code in ["CHAT_WRITE_FORBIDDEN", "PEER_ID_INVALID", "CHANNEL_PRIVATE"]:
                return False
                
            if attempt == max_retries - 1:
                logger.error("   Max retries reached. Giving up.")
                return False
            await asyncio.sleep(2 ** attempt)  # Exponential backoff
            
        except Exception as e:
            logger.exception("❌ Unexpected error during forward (attempt %d/%d): %s", attempt + 1, max_retries, e)
            if attempt == max_retries - 1:
                logger.error("   Max retries reached. Giving up.")
                return False
            await asyncio.sleep(2 ** attempt)  # Exponential backoff
    
    logger.error("❌ All %d attempts failed. Forward unsuccessful.", max_retries)
    return False


async def _poll_channels_for_new_messages(
    client: TelegramClient,
    source_entities,
    target_entity,
) -> None:
    """
    Background poller for channels that don't emit NewMessage events reliably.

    For each source channel:
      - fetch last message
      - if it's newer than what we've seen before, run it through the same
        filtering and forwarding logic as the event handler.

    NOTE: This is intentionally simple and in-memory; on restart it will not
    replay historical messages (starts from "now").
    """
    # channel_id -> last_seen_message_id
    last_seen: dict[int, int] = {}

    # Initialize last_seen so we don't replay history on startup
    for entity in source_entities:
        try:
            msgs = await client.get_messages(entity, limit=1)
            if msgs:
                last_seen[int(entity.id)] = msgs[0].id
                logger.info(
                    "🔁 Poller init: channel %s (ID: %s) last_seen=%s",
                    getattr(entity, "title", str(entity.id)),
                    int(entity.id),
                    msgs[0].id,
                )
        except Exception as e:
            logger.warning(
                "Poller init failed for channel %s: %s",
                getattr(entity, "title", str(getattr(entity, "id", "unknown"))),
                e,
            )

    logger.info(
        "🔁 Channel poller started (interval=%.1fs) for %d channel(s)",
        POLL_INTERVAL_SECONDS,
        len(source_entities),
    )

    while True:
        try:
            for entity in source_entities:
                chan_id = int(entity.id)
                chan_name = getattr(entity, "title", str(chan_id))
                try:
                    msgs = await client.get_messages(entity, limit=1)
                except Exception as e:
                    logger.warning(
                        "Poller: failed to fetch messages for %s (ID: %s): %s",
                        chan_name,
                        chan_id,
                        e,
                    )
                    continue

                if not msgs:
                    continue

                msg = msgs[0]
                current_id = msg.id
                prev_id = last_seen.get(chan_id)

                if prev_id is None:
                    # Should not happen after init, but be safe.
                    last_seen[chan_id] = current_id
                    continue

                if current_id <= prev_id:
                    # No new messages
                    continue

                # There may be a gap (multiple new messages). For now,
                # just process the latest one to keep logic simple.
                last_seen[chan_id] = current_id

                text_preview = _extract_message_text(msg) or "(media only)"
                logger.info("=" * 60)
                logger.info(
                    "🔁 POLLER: New message detected in %s (ID: %d), msg_id=%d (prev=%d)",
                    chan_name,
                    chan_id,
                    current_id,
                    prev_id,
                )
                logger.info("   Text preview: %s", text_preview[:200])
                logger.info("   Is reply: %s", bool(msg.reply_to))
                if msg.reply_to:
                    logger.info("   Reply details: %s", msg.reply_to)
                logger.info("   Has poll: %s", bool(msg.poll))
                logger.info("   Is service: %s", isinstance(msg, MessageService))

                # Reuse same filtering logic as event handler
                ok, reason = _should_forward_message(msg)
                if not ok:
                    logger.warning("🔁 POLLER SKIP - Reason: %s", reason)
                    logger.warning("   Preview: %s", text_preview[:150])
                    # For reply, show more details
                    if reason == "reply" and msg.reply_to:
                        logger.warning("   Reply_to object: %s", msg.reply_to)
                    logger.info("=" * 60)
                    continue

                async with _handler_lock:
                    if _already_forwarded(chan_id, msg.id):
                        logger.info("🔁 POLLER SKIP - Already forwarded (duplicate)")
                        logger.info("=" * 60)
                        continue
                    posts_today = _get_posts_today()
                    if MAX_POSTS_PER_DAY > 0 and posts_today >= MAX_POSTS_PER_DAY:
                        logger.warning(
                            "🔁 POLLER SKIP - Max posts per day reached (%d/%d)",
                            posts_today,
                            MAX_POSTS_PER_DAY,
                        )
                        logger.info("=" * 60)
                        continue

                    logger.info("🔁 POLLER: Forwarding detected message...")
                    success = await _forward_message_with_retry(
                        client, msg, target_entity
                    )
                    if not success:
                        logger.error(
                            "🔁 POLLER FAILED to forward message from %s", chan_name
                        )
                        logger.info("=" * 60)
                        continue

                    _mark_forwarded(chan_id, msg.id)
                    _increment_posts_today()
                    logger.info(
                        "🔁 POLLER: Post counter incremented: %d%s",
                        _get_posts_today(),
                        f"/{MAX_POSTS_PER_DAY}" if MAX_POSTS_PER_DAY > 0 else " (no limit)",
                    )

                logger.info("=" * 60)

        except Exception as loop_err:
            logger.exception("🔁 POLLER LOOP ERROR: %s", loop_err)

        await asyncio.sleep(POLL_INTERVAL_SECONDS)

# =============================================================================
# MAIN APPLICATION
# =============================================================================

async def main() -> None:
    """Main application entry point."""
    # Validate required configuration
    if not API_ID or API_ID == 0:
        logger.error("API_ID must be set in .env file")
        logger.error("Get your API credentials from: https://my.telegram.org/apps")
        logger.error("1. Log in with your phone number")
        logger.error("2. Go to 'API development tools'")
        logger.error("3. Create a new application")
        logger.error("4. Copy api_id and api_hash to your .env file")
        sys.exit(1)
    
    if not API_HASH or len(API_HASH) < 20:
        logger.error("API_HASH must be set in .env file")
        logger.error("Get your API credentials from: https://my.telegram.org/apps")
        sys.exit(1)
    
    # Check for placeholder/test values
    if API_ID == 1234567 or API_HASH.startswith("abcdef") or "your_api" in API_HASH.lower():
        logger.error("⚠ WARNING: You're using placeholder/test API credentials!")
        logger.error("Please get REAL API credentials from: https://my.telegram.org/apps")
        logger.error("Current values look like examples, not real credentials.")
        sys.exit(1)
    
    if not TARGET_CHANNEL:
        logger.error("TARGET_CHANNEL must be set in .env file")
        sys.exit(1)
    
    if not SOURCE_CHANNELS:
        logger.error("SOURCE_CHANNELS is empty. Set it in .env (comma-separated usernames or IDs)")
        sys.exit(1)
    
    # Initialize Telegram client
    logger.info("Initializing Telegram client...")
    client = TelegramClient(
        SESSION_NAME,
        API_ID,
        API_HASH,
    )
    
    try:
        await client.start()
        me = await client.get_me()
        logger.info("✓ Logged in as: %s (@%s)", me.first_name, me.username or "N/A")
        
        # Resolve target channel
        logger.info("Resolving target channel: %s", TARGET_CHANNEL)
        try:
            target_entity = await client.get_entity(TARGET_CHANNEL)
            target_title = getattr(target_entity, "title", TARGET_CHANNEL)
            target_id = getattr(target_entity, "id", "unknown")
            logger.info("✓ Target channel resolved: %s (ID: %s)", target_title, target_id)
            
            # Check if we can access the channel
            try:
                # Try to get full channel info to verify permissions
                full_info = await client.get_entity(target_entity)
                logger.info("✓ Channel access verified")
                
                # Check if we're an admin (for channels)
                try:
                    participants = await client.get_participants(target_entity, limit=1)
                    logger.info("✓ Can read channel participants")
                except Exception as part_error:
                    logger.warning("⚠ Cannot read participants (may not be admin): %s", part_error)
                    
            except Exception as access_error:
                logger.warning("⚠ Could not verify full channel access: %s", access_error)
                logger.warning("   This may indicate permission issues")
                
        except errors.UsernameNotOccupiedError:
            logger.error("❌ Target channel '%s' does not exist", TARGET_CHANNEL)
            logger.error("   Check the channel username/ID in .env file")
            sys.exit(1)
        except errors.ChannelPrivateError:
            logger.error("❌ Target channel '%s' is private or you don't have access", TARGET_CHANNEL)
            logger.error("   Make sure you're a member/admin of the channel")
            sys.exit(1)
        except Exception as e:
            logger.error("❌ Failed to resolve target channel '%s': %s", TARGET_CHANNEL, e)
            logger.error("   Make sure you have access to the channel and the username/ID is correct")
            sys.exit(1)
        
        # Resolve source channels
        logger.info("Resolving %d source channel(s)...", len(SOURCE_CHANNELS))
        source_entities = []
        for channel in SOURCE_CHANNELS:
            try:
                entity = await client.get_entity(channel)
                source_entities.append(entity)
                channel_name = getattr(entity, "title", channel) or channel
                channel_id = getattr(entity, "id", "unknown")
                
                # Check if we can access the channel
                try:
                    # Try to get channel info to verify access
                    full_info = await client.get_entity(entity)
                    logger.info("✓ Watching: %s (%s) [ID: %s]", channel_name, channel, channel_id)
                    logger.info("   Channel type: %s", type(entity).__name__)
                except Exception as access_error:
                    logger.warning("⚠ Channel resolved but access check failed: %s", access_error)
                    logger.warning("   Make sure you're subscribed to: %s", channel)
                
            except ValueError as e:
                logger.error("❌ Could not resolve source channel '%s': %s", channel, e)
                logger.error("   This usually means the channel doesn't exist or username is wrong")
            except Exception as e:
                logger.warning("⚠ Could not resolve source channel '%s': %s", channel, e)
                logger.warning("  Make sure you're subscribed to the channel")
        
        if not source_entities:
            logger.error("No valid source channels found. Fix SOURCE_CHANNELS in .env")
            sys.exit(1)
        
        # Display configuration
        logger.info("=" * 60)
        logger.info("Configuration:")
        logger.info("  Target: %s", TARGET_CHANNEL)
        logger.info("  Sources: %d channel(s)", len(source_entities))
        logger.info("  Keywords: %s", KEYWORDS if KEYWORDS else "None (all messages)")
        logger.info("  Blacklist: %s", BLACKLIST_WORDS if BLACKLIST_WORDS else "None")
        logger.info("  Max posts/day: %s", MAX_POSTS_PER_DAY if MAX_POSTS_PER_DAY > 0 else "unlimited")
        logger.info("  Delay: %.1f seconds", DELAY_SECONDS)
        logger.info("  Posts today: %d", _get_posts_today())
        logger.info("=" * 60)
        
        # Register event handler for new messages
        # Note: For channels, we need to listen to all new messages
        # The 'chats' parameter filters messages from specific channels
        logger.info("Registering event handler for %d source channel(s)...", len(source_entities))
        
        # Log source channel IDs for debugging
        source_ids = [int(entity.id) for entity in source_entities]
        logger.info("   Source channel IDs: %s", source_ids)
        
        # Also register a catch-all handler for debugging (logs ALL incoming messages)
        @client.on(events.NewMessage())
        async def debug_handler(event: events.NewMessage.Event) -> None:
            """Debug handler to see all incoming messages."""
            try:
                chat_id = event.chat_id
                chat_title = getattr(event.chat, "title", None) or f"Chat {chat_id}"
                # Log ALL messages at INFO level (not filtered)
                logger.info("🔍 DEBUG HANDLER: Message received from ANY source: %s (ID: %d)", 
                           chat_title, chat_id)
                if chat_id in source_ids:
                    logger.info("   ✓ This is from a monitored channel - main handler should trigger")
            except Exception as e:
                logger.debug("Debug handler error: %s", e)
        
        # Register main handler with channel IDs (not entities)
        # Telethon filters work better with integer IDs for channels
        logger.info("   Registering main handler with channel IDs...")
        
        @client.on(events.NewMessage(chats=source_ids))
        async def message_handler(event: events.NewMessage.Event) -> None:
            """Handle new messages from source channels."""
            try:
                msg = event.message
                chat_id = event.chat_id
                source_name = getattr(event.chat, "title", str(chat_id)) or f"Channel {chat_id}"
                text_preview = _extract_message_text(msg) or "(media only)"
                
                # Log all incoming messages for debugging
                logger.info("=" * 60)
                logger.info("📨 NEW MESSAGE RECEIVED IN MAIN HANDLER")
                logger.info("   Source: %s (ID: %d)", source_name, chat_id)
                logger.info("   Message ID: %d", msg.id)
                logger.info("   Date: %s", msg.date)
                logger.info("   Is reply: %s", bool(msg.reply_to))
                logger.info("   Has poll: %s", bool(msg.poll))
                logger.info("   Is service: %s", isinstance(msg, MessageService))
                logger.info("   Has media: %s", bool(msg.media))
                logger.info("   Text preview: %s", text_preview[:200])
                
                # Check if message should be forwarded
                should_forward, reason = _should_forward_message(msg)
                
                if not should_forward:
                    logger.warning("⏭️  SKIP - Reason: %s", reason)
                    logger.warning("   Source: %s", source_name)
                    logger.warning("   Preview: %s", text_preview[:150])
                    logger.info("=" * 60)
                    return
            
                # Use lock to prevent concurrent forwarding and double-check daily limit
                async with _handler_lock:
                    # Skip if already forwarded by poller (or previous handler run)
                    if _already_forwarded(event.chat_id, msg.id):
                        logger.info("⏭️  SKIP - Already forwarded (event handler duplicate)")
                        logger.info("=" * 60)
                        return
                    # Double-check daily limit (skip if MAX_POSTS_PER_DAY <= 0)
                    posts_today = _get_posts_today()
                    if MAX_POSTS_PER_DAY > 0 and posts_today >= MAX_POSTS_PER_DAY:
                        logger.warning("⏭️  SKIP - Max posts per day reached (%d/%d)", posts_today, MAX_POSTS_PER_DAY)
                        logger.info("=" * 60)
                        return
                    
                    logger.info("✅ Message passed all filters, forwarding...")
                    logger.info("   Target channel: %s", getattr(target_entity, "title", TARGET_CHANNEL))
                    
                    # Forward the message
                    logger.info("   Starting forward process...")
                    success = await _forward_message_with_retry(client, msg, target_entity)
                    
                    if not success:
                        logger.error("❌ FAILED to forward message from %s", source_name)
                        logger.error("   Check the logs above for error details")
                        logger.error("   Common issues:")
                        logger.error("   - No permission to post in target channel")
                        logger.error("   - Target channel is read-only")
                        logger.error("   - Invalid target channel")
                        logger.info("=" * 60)
                        return
                    
                    _mark_forwarded(event.chat_id, msg.id)
                    # Increment counter
                    _increment_posts_today()
                    logger.info(
                        "   Post counter incremented: %d%s",
                        _get_posts_today(),
                        f"/{MAX_POSTS_PER_DAY}" if MAX_POSTS_PER_DAY > 0 else " (no limit)",
                    )
                
                # Log successful forward
                timestamp = datetime.now(timezone.utc).isoformat()
                text_preview_clean = text_preview[:200].replace("\n", " ")
                
                log_entry = (
                    f"{timestamp} | FORWARDED | "
                    f"source={source_name} (ID: {event.chat_id}) | msg_id={msg.id} | "
                    f"preview={text_preview_clean}"
                )
                
                logger.info("✅ SUCCESSFULLY FORWARDED")
                logger.info(log_entry)
                
                # Console output
                print(f"\n{'='*60}")
                print(f"[FORWARD] {source_name} → {TARGET_CHANNEL}")
                print(f"  Preview: {text_preview_clean}")
                print(f"  Posts today: {_get_posts_today()}{'/' + str(MAX_POSTS_PER_DAY) if MAX_POSTS_PER_DAY > 0 else ' (no limit)'}")
                print(f"{'='*60}\n")
                logger.info("=" * 60)
                
            except Exception as e:
                logger.exception("❌ ERROR processing message from %s: %s", 
                               getattr(event.chat, "title", "unknown"), e)
                logger.info("=" * 60)
        
        logger.info("")
        logger.info("🚀 Forwarder is running. Listening for new messages...")
        logger.info("   Monitoring %d source channel(s)", len(source_entities))
        logger.info("   Target channel: %s", TARGET_CHANNEL)
        logger.info("   Press Ctrl+C to stop")
        logger.info("")
        logger.info("💡 TIP: Send a test message to one of the source channels")
        logger.info("   to verify the forwarder is working correctly.")
        logger.info("")

        # Start background poller for channels that don't emit events
        poller_task = asyncio.create_task(
            _poll_channels_for_new_messages(client, source_entities, target_entity)
        )

        # Run until disconnected
        await client.run_until_disconnected()
        # If we get here, stop the poller as well
        poller_task.cancel()
        
    except errors.ApiIdInvalidError:
        logger.error("")
        logger.error("=" * 60)
        logger.error("❌ INVALID API CREDENTIALS")
        logger.error("=" * 60)
        logger.error("The API_ID/API_HASH combination is invalid.")
        logger.error("")
        logger.error("To fix this:")
        logger.error("1. Go to https://my.telegram.org/apps")
        logger.error("2. Log in with your phone number")
        logger.error("3. Go to 'API development tools'")
        logger.error("4. Create a new application (or use existing)")
        logger.error("5. Copy the 'api_id' (number) and 'api_hash' (string)")
        logger.error("6. Update your .env file with REAL values:")
        logger.error("   API_ID=your_real_api_id")
        logger.error("   API_HASH=your_real_api_hash")
        logger.error("")
        logger.error("⚠ Do NOT use example/placeholder values!")
        logger.error("=" * 60)
        sys.exit(1)
    except KeyboardInterrupt:
        logger.info("")
        logger.info("Received interrupt signal. Shutting down...")
    except Exception as e:
        logger.exception("Fatal error: %s", e)
        sys.exit(1)
    finally:
        await client.disconnect()
        logger.info("Disconnected from Telegram")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
        sys.exit(0)


# =============================================================================
# README - Installation & Usage Instructions
# =============================================================================
#
# ## INSTALLATION
#
#   1. Install Python 3.8+ if not already installed
#   2. Install required dependencies:
#        pip install telethon python-dotenv
#
#   3. Or use a virtual environment (recommended):
#        python3 -m venv venv
#        source venv/bin/activate  # On Windows: venv\Scripts\activate
#        pip install telethon python-dotenv
#
#
# ## SETUP
#
#   1. Get your Telegram API credentials:
#      - Go to https://my.telegram.org/apps
#      - Log in with your phone number
#      - Create a new application
#      - Copy API_ID and API_HASH
#
#   2. Copy the example .env file:
#        cp tg_forwarder.env.example .env
#
#   3. Edit .env and fill in:
#      - API_ID: Your Telegram API ID (number)
#      - API_HASH: Your Telegram API hash (string)
#      - TARGET_CHANNEL: Your channel username (e.g., @mychannel) or ID (e.g., -1001234567890)
#      - SOURCE_CHANNELS: Comma-separated list of channel usernames or IDs
#
#   4. Optional configuration:
#      - KEYWORDS: Comma-separated keywords (forward only if message contains at least one)
#      - BLACKLIST_WORDS: Comma-separated words to filter out
#      - MAX_POSTS_PER_DAY: Maximum number of posts to forward per day (default: 50)
#      - DELAY_SECONDS: Delay in seconds before forwarding each message (default: 0)
#      - LOG_FILE: Path to log file (default: forwarder.log)
#      - SESSION_NAME: Session file name (default: tg_forwarder_session)
#
#
# ## RUNNING THE SCRIPT
#
#   1. Run the script:
#        python tg_forwarder.py
#
#   2. On first run, you'll be prompted to:
#      - Enter your phone number (with country code, e.g., +1234567890)
#      - Enter the verification code sent to Telegram
#      - Enter your 2FA password (if enabled)
#
#   3. Session will be saved to SESSION_NAME.session (default: tg_forwarder_session.session)
#      - You won't need to authenticate again on subsequent runs
#      - Keep this file secure and never commit it to git
#
#   4. The script will start listening for new messages and forward them automatically
#
#
# ## ADDING CHANNELS
#
#   1. Open your .env file
#   2. Add channel usernames or IDs to SOURCE_CHANNELS (comma-separated):
#        SOURCE_CHANNELS=@channel1,@channel2,-1001234567890
#
#   3. Restart the script
#
#   Note: Make sure you're subscribed to the channels you want to forward from
#
#
# ## KEYWORD FILTERING
#
#   - If KEYWORDS is empty, all messages (that pass other filters) will be forwarded
#   - If KEYWORDS is set, only messages containing at least one keyword will be forwarded
#   - Keywords are case-insensitive
#   - Example: KEYWORDS=btc,eth,sol,crypto,defi
#
#
# ## BLACKLIST
#
#   - Messages containing any blacklisted word will be skipped
#   - Blacklist words are case-insensitive
#   - Example: BLACKLIST_WORDS=sponsored,ad,casino,scam
#
#
# ## MIGRATING TO VPS
#
#   1. Copy files to VPS:
#      - tg_forwarder.py
#      - .env (with your credentials)
#      - SESSION_NAME.session (if you already have one)
#
#   2. On VPS, install dependencies:
#        pip install telethon python-dotenv
#
#   3. Run in background using one of these methods:
#
#      Option A: Using tmux (recommended)
#        tmux new -s forwarder
#        python tg_forwarder.py
#        # Press Ctrl+B then D to detach
#        # Reattach: tmux attach -t forwarder
#
#      Option B: Using screen
#        screen -S forwarder
#        python tg_forwarder.py
#        # Press Ctrl+A then D to detach
#        # Reattach: screen -r forwarder
#
#      Option C: Using systemd service
#        Create /etc/systemd/system/tg-forwarder.service:
#
#        [Unit]
#        Description=Telegram Forwarder
#        After=network.target
#
#        [Service]
#        Type=simple
#        User=your_username
#        WorkingDirectory=/path/to/telegram-aggregator
#        ExecStart=/usr/bin/python3 /path/to/telegram-aggregator/tg_forwarder.py
#        Restart=always
#        RestartSec=10
#
#        [Install]
#        WantedBy=multi-user.target
#
#        Then:
#        sudo systemctl daemon-reload
#        sudo systemctl enable tg-forwarder
#        sudo systemctl start tg-forwarder
#        sudo systemctl status tg-forwarder
#
#   4. Secure your files:
#        chmod 600 .env
#        chmod 600 *.session
#
#   5. Monitor logs:
#        tail -f forwarder.log
#
#
# ## TROUBLESHOOTING
#
#   - "Could not resolve source channel": Make sure you're subscribed to the channel
#   - "FloodWait": Telegram rate limit hit, script will wait automatically
#   - "Failed to forward": Check that you have permission to post in target channel
#   - Session expired: Delete SESSION_NAME.session and re-authenticate
#
#
# ## SECURITY NOTES
#
#   - Never commit .env or *.session files to git
#   - Keep API credentials secure
#   - Use chmod 600 on sensitive files
#   - Consider using environment variables instead of .env on production servers
#
#
# ## EXTENDING THE CODE
#
#   - Add custom filters in _should_forward_message()
#   - Modify logging format in logging setup section
#   - Add notification hooks (email, webhook, etc.) in message_handler()
#   - Implement message transformation before forwarding
#
