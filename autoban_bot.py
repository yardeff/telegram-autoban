import logging
import os
import re
import sys
import time
from typing import Dict, Set

import telegram.error
from telegram import Update, Message, ChatMember
from telegram.constants import ChatType, ChatMemberStatus
from telegram.ext import (
    Application,
    ContextTypes,
    ChatMemberHandler,
    MessageHandler,
    filters,
)

# 1. Logging setup
logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("telegram-autoban")

# 2. Hardcoded proxy & Constants
TELEGRAM_PROXY = os.environ.get("TELEGRAM_PROXY") or "socks5://10.0.0.4:10808"

# Texts
PM_REJECT_MESSAGE = "I'm not interested in talking."

INFO_MESSAGE = (
    "This group is exclusively for comments. "
    "If you have a question, please go to any channel post and ask it in the comments below.\n\n"
    "Эта группа служит исключительно для комментариев. "
    "Если у вас есть вопрос, перейдите в любой из постов канала и задайте вопрос в комментариях под ним."
)

# 3. Environment variables (ONLY these 3)
BOT_TOKEN = os.environ.get("BOT_TOKEN")

def parse_id_set(raw: str, is_chat: bool = False) -> Set[int]:
    result: Set[int] = set()
    if not raw:
        return result
    for part in re.split(r"[,;\s]+", raw.strip()):
        clean = part.strip()
        if not clean:
            continue
        try:
            val = int(clean)
            result.add(val)
            # If chat ID, normalize both positive and -100 formats
            if is_chat:
                if val > 0 and len(str(val)) >= 9:
                    result.add(-int(f"100{val}"))
                elif str(val).startswith("-100"):
                    result.add(int(str(val)[4:]))
        except ValueError:
            logger.warning(f"Could not parse ID integer from: {clean}")
    return result

ALLOWED_CHATS = parse_id_set(os.environ.get("ALLOWED_CHATS", ""), is_chat=True)
WHITELIST_USERS = parse_id_set(os.environ.get("WHITELIST_USERS", ""), is_chat=False)

# Tracks last info message per chat to remove previous message and prevent spam
sent_info_messages: Dict[int, Message] = {}

# Rate limit for PM spam protection: user_id -> last_response_timestamp
pm_rate_limits: Dict[int, float] = {}
PM_COOLDOWN_SECONDS = 15.0


async def is_user_admin(chat, user_id: int) -> bool:
    """Check if user is chat administrator or owner"""
    try:
        member = await chat.get_member(user_id)
        return member.status in [ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER]
    except telegram.error.TelegramError:
        return False


async def on_private_message(update: Update, _: ContextTypes.DEFAULT_TYPE):
    """Handle all private messages with anti-spam rate limiting"""
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    if not chat or chat.type != ChatType.PRIVATE or not user or not msg:
        return

    now = time.time()
    last_time = pm_rate_limits.get(user.id, 0.0)

    # Anti-spam: ignore message if within cooldown
    if now - last_time < PM_COOLDOWN_SECONDS:
        logger.debug(f"Ignoring PM spam from {user.id} ({user.full_name})")
        return

    pm_rate_limits[user.id] = now
    try:
        await msg.reply_text(PM_REJECT_MESSAGE)
    except telegram.error.TelegramError:
        pass


async def on_member_change(update: Update, _: ContextTypes.DEFAULT_TYPE):
    """Kick user when they join chat directly"""
    chat = update.effective_chat
    user = update.effective_user
    chat_member = update.chat_member

    if not chat or not user or not chat_member:
        return

    # Check if chat is managed
    if chat.id not in ALLOWED_CHATS:
        logger.debug(f"Ignoring event from non-managed chat ID={chat.id}")
        return

    # Check whitelist
    if user.id in WHITELIST_USERS:
        logger.info(f"User {user.full_name} ({user.id}) is in WHITELIST, skipping.")
        return

    # Don't kick bots
    if user.is_bot:
        return

    # Never kick chat administrators or owner
    if await is_user_admin(chat, user.id):
        logger.info(f"User {user.full_name} ({user.id}) is ADMIN/OWNER in {chat.title}, skipping.")
        return

    diff = chat_member.difference()
    status = diff.get("status")
    if status is None or status[0] != ChatMemberStatus.LEFT or status[1] != ChatMember.MEMBER:
        return

    # Remove previous info message in this chat to prevent spam
    if chat.id in sent_info_messages:
        try:
            await sent_info_messages[chat.id].delete()
        except telegram.error.TelegramError:
            pass

    # Send informational notice
    try:
        sent_info_messages[chat.id] = await chat.send_message(
            INFO_MESSAGE,
            disable_notification=True
        )
    except telegram.error.TelegramError as err:
        logger.warning(f"Could not send info message in chat {chat.id}: {err}")

    # Kick user (unban_member removes from chat while preserving ability to comment on linked channel)
    try:
        logger.info(f"Kicking user {user.full_name} (ID: {user.id}) from chat {chat.title} ({chat.id})")
        await chat.unban_member(user.id)
    except telegram.error.TelegramError as err:
        logger.error(f"Failed to kick user {user.id} from chat {chat.id}: {err}")


async def on_status_update(update: Update, _: ContextTypes.DEFAULT_TYPE):
    """Delete join and leave service messages in groups"""
    msg = update.effective_message
    if not msg:
        return

    if (msg.new_chat_members and len(msg.new_chat_members) > 0) or msg.left_chat_member:
        try:
            await msg.delete()
        except telegram.error.TelegramError:
            pass


async def on_group_mention(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reply when mentioned by a whitelisted user or admin in a managed chat"""
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    if not chat or not user or not msg or user.is_bot:
        return

    if chat.id not in ALLOWED_CHATS:
        return

    bot_username = context.bot.username
    text = (msg.text or msg.caption or "").lower()
    if not bot_username or f"@{bot_username.lower()}" not in text:
        return

    if user.id not in WHITELIST_USERS and not await is_user_admin(chat, user.id):
        return

    try:
        await msg.reply_text("На месте, работаю.")
    except telegram.error.TelegramError as err:
        logger.warning(f"Failed to reply to mention in chat {chat.id}: {err}")


def main():
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN is not defined in environment! Exiting.")
        sys.exit(1)

    logger.info("Starting Telegram Autoban Bot...")
    logger.info(f"Managed chats: {ALLOWED_CHATS}")
    logger.info(f"Whitelisted users: {WHITELIST_USERS}")
    logger.info(f"Telegram proxy: {TELEGRAM_PROXY}")

    builder = Application.builder().token(BOT_TOKEN)
    builder = builder.proxy(TELEGRAM_PROXY).get_updates_proxy(TELEGRAM_PROXY)
    app = builder.build()

    # 1. Private messages handler (with rate limiting)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, on_private_message))

    # 2. Delete join/leave service messages
    app.add_handler(MessageHandler(filters.StatusUpdate.ALL, on_status_update))

    # 3. Member join event handler
    app.add_handler(ChatMemberHandler(on_member_change, ChatMemberHandler.CHAT_MEMBER))

    # 4. Mention/ping handler in managed groups
    app.add_handler(
        MessageHandler(
            (filters.ChatType.GROUPS) & (filters.TEXT | filters.CAPTION),
            on_group_mention,
        )
    )

    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
