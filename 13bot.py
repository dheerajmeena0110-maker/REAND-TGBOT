import asyncio
import json
import logging
import os
import random
import time
from datetime import datetime
from telegram import ChatPermissions, Update
from telegram.error import RetryAfter
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)

# ==================== RUNTIME CONFIG / STATE ====================
MASTER_ID = int(os.getenv("MASTER_ID", "7644243013"))
MASTER_KEY = os.getenv("MASTER_KEY", "")

NC_MIN_DELAY = 0.01
NC_MAX_ADAPTIVE_DELAY = 0.25
NC_STAGGER = float(os.getenv("NC_STAGGER", "0.01"))

NC_DELAY = float(os.getenv("NC_DELAY", "0.01"))
NC_SPEED = max(NC_MIN_DELAY, NC_DELAY)
SPAM_DELAY = float(os.getenv("SPAM_DELAY", "2.0"))
RSLIDE_DELAY = float(os.getenv("RSLIDE_DELAY", "1.5"))
BOTS_PER_BATCH = int(os.getenv("BOTS_PER_BATCH", "13"))
BOT_START_TIME = time.time()
SUDO_FILE = os.getenv("SUDO_FILE", "sudo_users.json")
TASKS_FILE = os.getenv("TASKS_FILE", "task.json")

apps = []
bots = []
ALL_BOTS = bots
active_nc = {}
nc_tasks = {}
nc_counters = {}
ACTIVE_TASKS = {}
last_stopped_nc_at = {}  # chat_id -> timestamp
active_spam = {}
slide_triggers = {}
active_swipe = {}
rslide_tasks = {}
known_groups = {}  # chat_id -> {"title": str, "last_seen": float}

_tasks_file_lock = asyncio.Lock()


def _register_group(chat) -> None:
    """Track groups where bots see activity."""
    if not chat or not getattr(chat, "id", None):
        return
    if getattr(chat, "type", None) not in ("group", "supergroup"):
        return
    title = getattr(chat, "title", None) or str(chat.id)
    known_groups[chat.id] = {
        "title": title,
        "last_seen": time.time(),
    }


def _default_persistent_tasks() -> dict:
    return {
        "nc": {},      # str(chat_id): {"mode": str, "text": str, "label": str}
        "spam": {},    # str(chat_id): {"text": str}
        "rslide": {},  # str(chat_id): {"target_msg_id": int, "target_name": str}
        "slide": {},   # str(uid): {"chat": int, "username": str, "name": str}
        "swipe": {},   # str(uid): {"chat": int, "username": str, "username_lower": str}
    }


def _load_persistent_tasks_sync() -> dict:
    data = _default_persistent_tasks()
    if os.path.exists(TASKS_FILE):
        try:
            with open(TASKS_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for key in data:
                    if isinstance(raw.get(key), dict):
                        data[key] = raw[key]
        except Exception as e:
            print(f"Task load error: {e}")
    return data


def _save_persistent_tasks_sync(data: dict) -> None:
    try:
        tmp_path = f"{TASKS_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, TASKS_FILE)
    except Exception as e:
        print(f"Task save error: {e}")


PERSISTENT_TASKS: dict = _load_persistent_tasks_sync()


async def save_persistent_tasks() -> None:
    async with _tasks_file_lock:
        _save_persistent_tasks_sync(PERSISTENT_TASKS)


async def set_persistent_task(category: str, key: str, value: dict) -> None:
    async with _tasks_file_lock:
        PERSISTENT_TASKS.setdefault(category, {})[str(key)] = value
        _save_persistent_tasks_sync(PERSISTENT_TASKS)


async def remove_persistent_task(category: str, key: str) -> None:
    async with _tasks_file_lock:
        cat = PERSISTENT_TASKS.get(category)
        if isinstance(cat, dict) and str(key) in cat:
            cat.pop(str(key), None)
            _save_persistent_tasks_sync(PERSISTENT_TASKS)


async def clear_persistent_chat_tasks(chat_id: int) -> None:
    cid_str = str(chat_id)
    async with _tasks_file_lock:
        changed = False
        for cat_name in ("nc", "spam", "rslide"):
            cat = PERSISTENT_TASKS.get(cat_name, {})
            if cid_str in cat:
                cat.pop(cid_str, None)
                changed = True

        for cat_name in ("slide", "swipe"):
            cat = PERSISTENT_TASKS.get(cat_name, {})
            to_del = [
                k for k, v in cat.items()
                if (isinstance(v, dict) and v.get("chat") == chat_id) or v == chat_id
            ]
            for k in to_del:
                cat.pop(k, None)
                changed = True

        if changed:
            _save_persistent_tasks_sync(PERSISTENT_TASKS)


async def clear_all_persistent_tasks() -> None:
    async with _tasks_file_lock:
        PERSISTENT_TASKS.clear()
        PERSISTENT_TASKS.update(_default_persistent_tasks())
        _save_persistent_tasks_sync(PERSISTENT_TASKS)


def _load_sudo_users() -> set[int]:
    users = {MASTER_ID}
    if os.path.exists(SUDO_FILE):
        try:
            with open(SUDO_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                for uid in data:
                    try:
                        users.add(int(uid))
                    except (TypeError, ValueError):
                        pass
        except Exception as e:
            print(f"Sudo load error: {e}")
    return users


def _save_sudo_users() -> None:
    try:
        extra_ids = sorted(uid for uid in SUDO_USERS if uid != MASTER_ID)
        with open(SUDO_FILE, "w", encoding="utf-8") as f:
            json.dump(extra_ids, f, indent=2)
    except Exception as e:
        print(f"Sudo save error: {e}")


SUDO_USERS: set[int] = _load_sudo_users()

RSLIDE_MESSAGES = [
    "💢 सीखो ऐप download krke try🍔 mom की चुदाई process 🤢👇🏻👇🏻sikh लुन?🤪🦶🏻🔥 💢",
    "𓃲  तेरी मां ki ¢hut ka ₹239 ka recharge karke saare रात unlimited चोदूंगा dost 🥴🥴👅👅👅💨💨😘",
    "हमारी इज़ाजत के बिना परिंदा भी पर नही मारता 😱💔🤴🏿🦁🔥🔥🔥🔥🙀🤲🏿👍🏿",
    "Gulam तेरी zindegi मेरे mood के upar depend h जब crega तब तेरी ma चोदूंगा🤗🔥🤗🔥",
    "👻ƬEƦY BΛHƖƝ BΛITYΛ ᑕᕼOᗪKᗴ ᗰᖇ DΛLƲƝGΛ",
    "👻ƇHΛL BE ƇHΛL ƬEƦI ⱮΛΛ ƦΛƝƊI 🤢🤣",
    "👻ƬEƦƖ Ɱƛ EƘ ƦƛƝƊƳ ƬӇƖ OƦ ƦӇEGƖ 👻",
    "👻ƬEƦI ⱮΛ KI YØƝI ⱮE ITƝE LΛΛƬ ⱮƦUƝƓΛ HΛƓ DEƓI",
    "TᗴᖇI ᗰᗩᗩ Kᗩ ᗷOOᖇ ᗷᗴTᗩ 🤣🤮🔥😏🔥😂💞🌧️",
    "𝙈𝘼𝘼 𝙆𝙀 𝙇𝙊𝘿𝙀  teri mom rndy🤮",
    "𝙈𝘼𝘼 𝙆𝙀 𝙇𝙊𝘿𝙀  teri mom rndy🤮",
    "उठक बैठक लगा 𝘙𝘢𝘯𝘥𝘪𝘬𝘦 🤢🔥",
    "𝐓ᴜ 𝐈ᴅ𝐑 𝐂ᴏᴍᴇʙᴀᴄ𝐊 𝐃ᴇᴛ𝐀 𝐑ᴇ𝐇 𝐆ʏ𝐀 𝐔ᴅʜ𝐑 𝐌𝐚𝐢𝐧 𝐓ᴇʀ𝐈 𝐌ᴀ𝐀 𝐂ʜᴏᴅ 𝐆ʏ𝐀 🩷🩶🩵",
    "Chup rndyk kone mein baith 😂😂😂",
    "Teri Maa Ki Chut Mein Loda Daluga Beta 🥵💯",
    "इस मंगलवार को ᴛᴇʀɪ ᴍᴀᴀ ᴋɪ ᴄʜᴜᴛ ᴋᴀ ʙʜᴀɴᴅᴀʀᴀ ʜᴏɢᴀ 😈😘👌🏻",
    "Coding ho rhi hai teri maa ki 😬👨🏻‍💻🔥",
    "Teri Maa Ke भोसड़े में Theater Kholke सैयारा चाला दूंगा🔈🔈🔥🔥🔥🔥😂😂😂🔈🔈🔈",
]

# ==================== 10 NC MODES (TEXT / EMOJIS / WORDS / PATTERNS UNCHANGED) ====================
REHANNC1_EMOJIS = ["🥱","😱","🤨","😒","😡","🤬","😤","😮‍💨","🥵","🥶","🤢","🤮","🫩","😈","👿","👽","🧃","🧋","🗻","🃏","💠","🇦🇨","🇦🇩","🇦🇪","🇦🇫","🇦🇬","🇦🇮","🇦🇱","🇦🇲","🇦🇴","🇦🇶","🇦🇷","🇦🇸","🇦🇹","🇦🇺","🇦🇼","🇧🇦","🇧🇶","🇧🇱","🇧🇫","🇨🇮","🇨🇩","🇨🇦","🇨🇿","🇩🇯","🇨🇭","🇪🇬","🇨🇨","🇧🇯","🇧🇶","🇰🇿","🇰🇼","🇰🇳","🇲🇭","🇲🇪","🇲🇬","🇰🇳","🇮🇴","🇯🇵","🇷🇺","🇳🇺","🇵🇬","🇸🇩","🇵🇷","🇵🇳","🇵🇭","🇳🇫","🇳🇪","🇺🇾","🇺🇸","🇻🇪","🌊","🌬️","❄️","🌀","🌪️","⚡","☔","🌈","💧","☁️","🌨️","🌧️","🌩️","⛈️","🌦️","🌥️","⛅","🌤️","☀️","🌞","🌝","🌚","🌜","🌛","🌙","⭐","🌟","✨","🪐","🌑","🌒","🌓","🌔","🌕","🌖","🌗","🌘"]
REHANNC1_WORDS = [
    "ᑕᕼᑌᑭ 尺几ᗪㄚҜ乇 𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂𓍼ֶָ֢⊹ ࣪ ˖❄️𓍼ֶָ֢⊹ ࣪ ˖😂",
]
REHANNC1_PATTERN = "𓏲 ๋࣭ ࣪˖{emoji}𓂃 ࣪˖ {target} {word} 𓏲 ๋࣭ ࣪˖{emoji}𓂃 ࣪˖"

REHANNC2_EMOJIS = ["🥱","😱","🤨","😒","😡","🤬","😤","😮‍💨","🥵","🥶","🤢","🤮","🫩","😈","👿","👽","🧃","🧋","🗻","🃏","💠","🇦🇨","🇦🇩","🇦🇪","🇦🇫","🇦🇬","🇦🇮","🇦🇱","🇦🇲","🇦🇴","🇦🇶","🇦🇷","🇦🇸","🇦🇹","🇦🇺","🇦🇼","🇧🇦","🇧🇶","🇧🇱","🇧🇫","🇨🇮","🇨🇩","🇨🇦","🇨🇿","🇩🇯","🇨🇭","🇪🇬","🇨🇨","🇧🇯","🇧🇶","🇰🇿","🇰🇼","🇰🇳","🇲🇭","🇲🇪","🇲🇬","🇰🇳","🇮🇴","🇯🇵","🇷🇺","🇳🇺","🇵🇬","🇸??","🇵🇷","🇵🇳","🇵🇭","🇳🇫","🇳🇪","🇺🇾","🇺🇸","🇻🇪","🌊","🌬️","❄️","🌀","🌪️","⚡","☔","🌈","💧","☁️","🌨️","🌧️","🌩️","⛈️","🌦️","🌥️","⛅","🌤️","☀️","🌞","🌝","🌚","🌜","🌛","🌙","⭐","🌟","✨","🪐","🌑","🌒","🌓","🌔","🌕","🌖","🌗","🌘"]
REHANNC2_WORDS = [
    "𝗧ᴍᴋʙ",
    "𝗧ᴍᴋᴄ",
    "𝗥ᴀɴᴅ",
    "𝗕ᴋʟ",
    "𝗧ᴍʀ",
    "𝗟ᴜɴ𝗞ʜᴀ",
    "𝗠ᴀᴅᴇʀᴄʜᴏᴅ",
    "𝗕ꜱᴅᴋ",
    "𝗚ᴀɴᴅᴜ",
    "𝗧ᴍᴋᴄ𝗠ᴀᴄᴄʜᴀʀ",
    "𝗣ʟᴀʏ𝗚ɪʀʟ",
    "𝗔ꜱꜱ𝗛ᴏʟᴇ",
    "𝗡ɪɢɢᴀ",
    "𝗙ᴜᴄᴋ𝗬ᴏᴜ",
    "𝗣ᴇʀᴠᴇʀᴛ",
    "𝗦ᴛᴇᴘꜱɪꜱ",
    "𝗠ᴏᴛʜᴇʀ𝗙ᴜᴄᴋᴇʀ",
    "𝗕ᴏʙʙɪᴇ",
    "𝗕ᴀꜱᴛᴀʀᴅ",
    "𝗣ɪᴇᴄᴇ𝗢ꜰ𝗦ʜɪᴛ",
]
REHANNC2_PATTERN = "≼ {emoji} ≽ {target} 𓂃{word}𓂃𓈒𓏸≼ {emoji} ≽"

REHANNC3_EMOJIS = ["🥱","😱","🤨","😒","😡","🤬","😤","😮‍💨","🥵","🥶","🤢","🤮","🫩","😈","👿","👽","🧃","🧋","🗻","🃏","💠","🇦🇨","🇦🇩","🇦🇪","🇦🇫","🇦🇬","🇦🇮","🇦🇱","🇦🇲","🇦🇴","🇦🇶","🇦🇷","🇦🇸","🇦🇹","🇦🇺","🇦🇼","🇧🇦","🇧🇶","🇧🇱","🇧🇫","🇨🇮","🇨🇩","🇨🇦","🇨🇿","🇩🇯","🇨🇭","🇪🇬","🇨🇨","🇧🇯","🇧🇶","🇰🇿","🇰🇼","🇰🇳","🇲🇭","🇲🇪","🇲🇬","🇰🇳","🇮🇴","🇯🇵","🇷🇺","🇳🇺","🇵🇬","🇸🇩","🇵🇷","🇵🇳","🇵🇭","🇳🇫","🇳🇪","🇺🇾","🇺🇸","🇻🇪","🌊","🌬️","❄️","🌀","🌪️","⚡","☔","🌈","💧","☁️","🌨️","🌧️","🌩️","⛈️","🌦️","🌥️","⛅","🌤️","☀️","🌞","🌝","🌚","🌜","🌛","🌙","⭐","🌟","✨","🪐","🌑","🌒","🌓","🌔","🌕","🌖","🌗","🌘"]
REHANNC3_WORDS = [
    "RΛɴᴅʏᴋΣ𓍯🎀𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀𓍯𓍯🎀",
]
REHANNC3_PATTERN = "«{emoji}» {target} {word} «{emoji}»"

REHANNC4_EMOJIS = ["🥱","😱","🤨","😒","😡","🤬","😤","😮‍💨","🥵","🥶","🤢","🤮","🫩","😈","👿","👽","🧃","🧋","🗻","🃏","💠","🇦🇨","🇦🇩","🇦🇪","🇦🇫","🇦🇬","🇦🇮","🇦🇱","🇦🇲","🇦🇴","🇦🇶","🇦🇷","🇦🇸","🇦🇹","🇦🇺","🇦🇼","🇧🇦","🇧🇶","🇧🇱","🇧🇫","🇨🇮","🇨🇩","🇨🇦","🇨🇿","🇩🇯","🇨🇭","🇪🇬","🇨🇨","🇧🇯","🇧🇶","🇰🇿","🇰🇼","🇰🇳","🇲🇭","🇲🇪","🇲🇬","🇰🇳","🇮🇴","🇯🇵","🇷🇺","🇳🇺","🇵🇬","🇸🇩","🇵🇷","🇵🇳","🇵🇭","🇳🇫","🇳🇪","🇺🇾","🇺🇸","🇻🇪","🌊","🌬️","❄️","🌀","🌪️","⚡","☔","🌈","💧","☁️","🌨️","🌧️","🌩️","⛈️","🌦️","🌥️","⛅","🌤️","☀️","🌞","🌝","🌚","🌜","🌛","🌙","⭐","🌟","✨","🪐","🌑","🌒","🌓","🌔","🌕","🌖","🌗","🌘"]
REHANNC4_WORDS = [
    "ᑕᕼᑌᑭ ᗰᗩᴋEᒪᴏᗪᴇ 𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙👑𒈙",
]
REHANNC4_PATTERN = "𓆩{emoji}𓆪 {target} {word} 𓆩{emoji}𓆪"

REHANNC5_EMOJIS = ["🥱","😱","🤨","😒","😡","🤬","😤","😮‍💨","🥵","🥶","🤢","🤮","🫩","😈","👿","👽","🧃","🧋","🗻","🃏","💠","🇦🇨","🇦🇩","🇦🇪","🇦🇫","🇦🇬","🇦🇮","🇦🇱","🇦🇲","🇦🇴","🇦🇶","🇦🇷","🇦🇸","🇦🇹","🇦🇺","🇦🇼","🇧🇦","🇧🇶","🇧🇱","🇧🇫","🇨🇮","🇨🇩","🇨🇦","🇨🇿","🇩🇯","🇨🇭","🇪🇬","🇨🇨","🇧🇯","🇧🇶","🇰🇿","🇰🇼","🇰🇳","🇲🇭","🇲🇪","🇲🇬","🇰🇳","🇮🇴","🇯🇵","🇷🇺","🇳🇺","🇵🇬","🇸🇩","🇵🇷","🇵🇳","🇵🇭","🇳🇫","🇳🇪","🇺🇾","🇺🇸","🇻🇪","🌊","🌬️","❄️","🌀","🌪️","⚡","☔","🌈","💧","☁️","🌨️","🌧️","🌩️","⛈️","🌦️","🌥️","⛅","🌤️","☀️","🌞","🌝","🌚","🌜","🌛","🌙","⭐","🌟","✨","🪐","🌑","🌒","🌓","🌔","🌕","🌖","🌗","🌘"]
REHANNC5_WORDS = [
    "𒈙⸻🩵𒈙⸻❤️𒈙⸻🩷𒈙⸻🧡𒈙⸻💛𒈙⸻💚𒈙⸻💙𒈙⸻💜𒈙⸻🖤𒈙⸻🩶𒈙⸻🤍𒈙⸻ 𒈙⸻🩵𒈙⸻❤️𒈙⸻🩷𒈙⸻🧡𒈙⸻💛𒈙⸻💚𒈙⸻💙𒈙⸻💜",
]
REHANNC5_PATTERN = "᚛{emoji}᚜ {target}  {word} ᚛{emoji}᚜"

CHUDSUKENC_EMOJIS = ["🥱","😱","🤨","😒","😡","🤬","😤","😮‍💨","🥵","🥶","🤢","🤮","🫩","😈","👿","👽","🧃","🧋","🗻","🃏","💠","🇦🇨","🇦🇩","🇦🇪","🇦🇫","🇦🇬","🇦🇮","🇦🇱","🇦🇲","🇦🇴","🇦🇶","🇦🇷","🇦🇸","🇦🇹","🇦🇺","🇦🇼","🇧🇦","🇧🇶","🇧🇱","🇧🇫","🇨🇮","🇨🇩","🇨🇦","🇨🇿","🇩🇯","🇨🇭","🇪🇬","🇨🇨","🇧🇯","🇧🇶","🇰🇿","🇰🇼","🇰🇳","🇲🇭","🇲🇪","🇲🇬","🇰🇳","🇮🇴","🇯🇵","🇷🇺","🇳🇺","🇵🇬","🇸🇩","🇵🇷","🇵🇳","🇵🇭","🇳🇫","🇳🇪","🇺🇾","🇺🇸","🇻🇪","🌊","🌬️","❄️","🌀","🌪️","⚡","☔","🌈","💧","☁️","🌨️","🌧️","🌩️","⛈️","🌦️","🌥️","⛅","🌤️","☀️","🌞","🌝","🌚","🌜","🌛","🌙","⭐","🌟","✨","🪐","🌑","🌒","🌓","🌔","🌕","🌖","🌗","🌘"]
CHUDSUKENC_WORDS = [
   "ᴛᴍᴋᴄ 🍌𒐫𒐫𒐫𒐫𒐫𒐫𒐫𒐫𒐫🍌𒐫𒐫𒐫🧃𒐫𒐫𒐫🧃𒐫𒐫𒐫🧃𒐫𒐫𒐫🍌𒐫𒐫𒐫🧃𒐫𒐫𒐫🧃𒐫𒐫𒐫🧃𒐫𒐫𒐫🧃𒐫𒐫𒐫🍌𒐫𒐫 𒐫𒐫𒐫🍌??𒐫𒐫𒐫𒐫𒐫𒐫𒐫𒐫𒐫👾𒐫𒐫𒐫🧃𒐫𒐫𒐫🧃𒐫𒐫𒐫🧃𒐫𒐫𒐫🍌𒐫𒐫𒐫🧃𒐫𒐫𒐫🧃𒐫𒐫𒐫🧃𒐫𒐫𒐫🧃𒐫𒐫𒐫🍌𒐫𒐫 𒐫𒐫𒐫🍌𒐫",
]
CHUDSUKENC_PATTERN = "<{emoji}> {target} {word} <{emoji}>"

CHUTNC_EMOJIS = ["🌟","💫","✨","🌈","🦋","🌸","🎀","🕊️","🌺","🌷","🌠","☄️","👾","💢","🕸️","🗿","💸","🔮","📿","🚬"]
CHUTNC_WORDS = [
    "🅲︎🅷︎🆄︎🅳︎🅰︎🅸︎ 🅰︎🆁︎🅲︎ ࿐ 𒀰𒐫𒀰𒐫𒀰𒐫❤𒀰𒐫𒀰𒐫𒀰𒐫🧡𒀰𒐫𒀰𒐫𒀰𒐫💛𒀰𒐫𒀰𒐫𒀰𒐫💚𒀰𒐫𒀰𒐫𒀰𒐫💙𒀰𒐫𒀰𒐫𒀰𒐫💜𒀰𒐫𒀰𒐫𒀰𒐫🤎𒀰𒐫𒀰𒐫𒀰𒐫🖤𒀰𒐫𒀰𒐫𒀰𒐫🤍𒀰𒐫𒀰𒐫𒀰𒐫🩷𒀰𒐫𒀰𒀰𒐫🩵𒀰𒐫𒀰𒀰𒐫",
]
CHUTNC_PATTERN = "⪻{emoji}⪼ {target} {word}"

BURZOXXNC_EMOJIS = ["☠️","👾","??","✨","🖤","🤍","💖","❤️‍🔥","🌺","🌷","🌸","🛸","🧃","🍌","🍁","🌿","🍀","🔥","🌋","🌊","❄️","🌈","🪐,""🪼"]
BURZOXXNC_WORDS = [
    "TᴇʀI Mᴀᴀ CʜOᴅᴜ💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴෴💢෴෴",
]
BURZOXXNC_PATTERN = "〘{emoji}〙{target} {word} 〘{emoji}〙"

NCEMO_EMOJIS = ["🥱","😱","🤨","😒","😡","🤬","😤","😮‍💨","🥵","🥶","🤢","🤮","🫩","😈","👿","👽","🧃","🧋","🗻","🃏","💠","🇦🇨","🇦🇩","🇦🇪","🇦🇫","🇦🇬","🇦🇮","🇦🇱","🇦🇲","🇦🇴","🇦🇶","🇦🇷","🇦🇸","🇦🇹","🇦🇺","🇦🇼","🇧🇦","🇧🇶","🇧🇱","🇧🇫","🇨🇮","🇨🇩","🇨🇦","🇨🇿","🇩🇯","🇨🇭","🇪🇬","🇨🇨","🇧🇯","🇧🇶","🇰🇿","🇰🇼","🇰🇳","🇲🇭","🇲🇪","🇲🇬","🇰🇳","🇮🇴","🇯🇵","🇷🇺","🇳🇺","🇵🇬","🇸🇩","🇵🇷","🇵🇳","🇵🇭","🇳🇫","🇳🇪","🇺🇾","🇺🇸","🇻🇪","🌊","🌬️","❄️","🌀","🌪️","⚡","☔","🌈","💧","☁️","🌨️","🌧️","🌩️","⛈️","🌦️","🌥️","⛅","🌤️","☀️","🌞","🌝","🌚","🌜","🌛","🌙","⭐","🌟","✨","🪐","🌑","🌒","🌓","🌔","🌕","🌖","🌗","🌘"]
NCEMO_WORDS = [
    "𝙈𝘼𝘿𝘼𝙍𝘾𝙃⭕𝘿𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫🩷𒐫𒐫𒐫",
]
NCEMO_PATTERN = "⊱{emoji}⊰ {target} {word} ⊱{emoji}⊰"

RAIDNC_EMOJIS = ["🥱","😱","🤨","😒","😡","🤬","😤","😮‍💨","🥵","🥶","🤢","🤮","🫩","😈","👿","👽","🧃","🧋","🗻","🃏","💠","🇦🇨","🇦🇩","🇦🇪","🇦🇫","🇦🇬","🇦🇮","🇦🇱","🇦🇲","🇦🇴","🇦🇶","🇦🇷","🇦🇸","🇦🇹","🇦🇺","🇦🇼","🇧🇦","🇧🇶","🇧🇱","🇧🇫","🇨🇮","🇨🇩","🇨🇦","🇨🇿","🇩🇯","🇨🇭","🇪🇬","🇨🇨","🇧🇯","🇧🇶","🇰🇿","🇰🇼","🇰🇳","🇲🇭","🇲🇪","🇲🇬","🇰🇳","🇮🇴","🇯🇵","🇷🇺","🇳🇺","🇵🇬","🇸🇩","🇵🇷","🇵🇳","🇵🇭","🇳🇫","🇳🇪","🇺🇾","🇺🇸","🇻🇪","🌊","🌬️","❄️","🌀","🌪️","⚡","☔","🌈","💧","☁️","🌨️","🌧️","🌩️","⛈️","🌦️","🌥️","⛅","🌤️","☀️","🌞","🌝","🌚","🌜","🌛","🌙","⭐","🌟","✨","🪐","🌑","🌒","🌓","🌔","🌕","🌖","🌗","🌘"]
RAIDNC_WORDS = [
    "ʟꪊꪀᴅ ᥴʜᴜડ",
]
RAIDNC_PATTERN = "{emoji} {target} {word} {emoji}"

NC_CONFIGS = {
    "rehannc1": {"emojis": REHANNC1_EMOJIS, "words": REHANNC1_WORDS, "pattern": REHANNC1_PATTERN, "label": "ʀᴇʜᴀɴɴᴄ1"},
    "rehannc2": {"emojis": REHANNC2_EMOJIS, "words": REHANNC2_WORDS, "pattern": REHANNC2_PATTERN, "label": "ʀᴇʜᴀɴɴᴄ2"},
    "rehannc3": {"emojis": REHANNC3_EMOJIS, "words": REHANNC3_WORDS, "pattern": REHANNC3_PATTERN, "label": "ʀᴇʜᴀɴɴᴄ3"},
    "rehannc4": {"emojis": REHANNC4_EMOJIS, "words": REHANNC4_WORDS, "pattern": REHANNC4_PATTERN, "label": "ʀᴇʜᴀɴɴᴄ4"},
    "rehannc5": {"emojis": REHANNC5_EMOJIS, "words": REHANNC5_WORDS, "pattern": REHANNC5_PATTERN, "label": "ʀᴇʜᴀɴɴᴄ5"},
    "chudsukenc": {"emojis": CHUDSUKENC_EMOJIS, "words": CHUDSUKENC_WORDS, "pattern": CHUDSUKENC_PATTERN, "label": "ᴄʜᴜᴅꜱᴜᴋᴇɴᴄ"},
    "chutnc": {"emojis": CHUTNC_EMOJIS, "words": CHUTNC_WORDS, "pattern": CHUTNC_PATTERN, "label": "ᴄʜᴜᴛɴᴄ"},
    "burzoxxnc": {"emojis": BURZOXXNC_EMOJIS, "words": BURZOXXNC_WORDS, "pattern": BURZOXXNC_PATTERN, "label": "ʙᴜʀᴢᴏxxɴᴄ"},
    "ncemo": {"emojis": NCEMO_EMOJIS, "words": NCEMO_WORDS, "pattern": NCEMO_PATTERN, "label": "ɴᴄᴇᴍᴏ"},
    "raidnc": {"emojis": RAIDNC_EMOJIS, "words": RAIDNC_WORDS, "pattern": RAIDNC_PATTERN, "label": "ʀᴀɪᴅɴᴄ"},
}

SWIPE_REPLIES = [
    "@{} 👻ƬƦI ⱮΛ ƦΛƝƓ BIƦƓI ƦΛƝDI",
    "@{} 👻ƬEƦI ⱮΛ KE ƂHØѕƊE PEƦ ITƝE ƂΛLLE ⱮƦUƝGΛ KI IPL JEEƬ JΛYEƓI",
    "@{} 👻ƬEƦI ⱮΛ KI YØƝI ⱮE ITƝE LΛΛƬ ⱮƦUƝƓΛ HΛƓ DEƓI",
    "@{} 👻ⱮƛƬƘE ⱮE ƝӀƝƖ ƬӇƛ ƤƛƝƖ ƬEƦƖ Ɱƛ ƦƛƝƊƖƳO ƘƖ ƦƛƝƖ 👹",
    "@{} 👻ƬƦI ⱮΛ ƦΛƝƓ BIƦƓI ƦΛƝDI",
    "@{} 👻ƬEƦƖ BEӇƛƝ ƘE BOѕƊE ⱮE ʟƛƝƊƛ ⱮƦƲ GƦEEB 🤢",
    "@{} 👻ƬEƦƖ Ɱƛ ѕƛӇƖ ƇӇƲƊƬƖ ӇƛI 🤢",
    "@{} 👻ƬEƦƖ BEӇƛƝ ƘE ƇӇƲƬ Ƙƛ BʟOOƊ ƝƖƘƛʟ ƊƲƝGƛ 🤮",
    "@{} 👻FΛSƬ LƖƘH ƦΛƝƊYƘE ƝOƦⱮƖE",
    "@{} 👻JHUTƬ BØLKE BƇHEƓΛ ƬⱮKƇ ƦƝDYKE",
    "@{} 👻100% ƬEƦI ⱮΛΛ KΛ ƓULΛBHI BØѕHDΛ HΛƇK KΛƦLIYΛ",
    "@{} 👻ƇHΛL ƇHƲP ᑕᕼᑌᗪ TᗰKᑕ SƖLEƝƬ HOKE ???",
    "@{} 👻ƬEƦƖ BEӇƛƝ ƘO ƤƖʟʟƛ ƘE ʟƛѕѕƖ ⱮƛƦ ʟƲƝGƛ ƲѕƘƖ ƇƲƬE ƤƲѕѕƳ 😜",
    "@{} 👻KYΛ ƦE ƇHΛI WΛLE KE LΛDKE BƝΛU ƬUJHE FYƬEƦ",
    "@{} 👻ƬEƦI ⱮØⱮ KI ƇHUƬ PE LØDE ⱮƦU HELLO",
    "@{} 👻EƝD PØƦƬΛL BƝ ƓYΛ ΛB ƬƦY ⱮΛ IѕKE ΛƝDΛƦ ƇHUDEƓI",
    "@{} 👻ƛJ ⱮƛI ƘӇƛƘE ƦOƬƖ ƬEƦƖ Ɱƛ ƘƖ ƇӇƲƬ ƘƦ ƊƲƝGƛ ⮿OƬƖ ⮿OƬƖ 🪬",
]

MENU_PHOTO_PATH = "menu_photo.jpg"
MENU_VIDEO_PATH = "menu_video.mp4"


def only_sudo(func):
    async def wrapper(update, context):
        user = update.effective_user
        if not user or (user.id != MASTER_ID and user.id not in SUDO_USERS):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ ʏᴏᴜ ᴀʀᴇ ɴᴏᴛ ᴀᴜᴛʜᴏʀɪᴢᴇᴅ.")
            return
        if update.effective_chat:
            _register_group(update.effective_chat)
        return await func(update, context)
    return wrapper


def only_master(func):
    async def wrapper(update, context):
        user = update.effective_user
        if not user or user.id != MASTER_ID:
            if update.effective_message:
                await update.effective_message.reply_text("⛔ ᴍᴀꜱᴛᴇʀ ᴘᴇʀᴍɪꜱꜱɪᴏɴ ʀᴇǫᴜɪʀᴇᴅ.")
            return
        if update.effective_chat:
            _register_group(update.effective_chat)
        return await func(update, context)
    return wrapper


def transform_nc_target(text: str) -> str:
    return text.strip()


def _stop_chat_nc_tasks(chat_id: int) -> int:
    stopped = 0
    tasks = nc_tasks.pop(chat_id, [])
    for task in tasks:
        if task and not task.done():
            task.cancel()
            stopped += 1
    ACTIVE_TASKS.pop(chat_id, None)
    if stopped:
        last_stopped_nc_at[chat_id] = time.time()
    return stopped


def _stop_chat_rslide_tasks(chat_id: int) -> int:
    stopped = 0
    tasks = rslide_tasks.pop(chat_id, [])
    for task in tasks:
        if task and not task.done():
            task.cancel()
            stopped += 1
    if ACTIVE_TASKS.get(chat_id) == "rslide":
        ACTIVE_TASKS.pop(chat_id, None)
    return stopped


# ==================== TOKENS ====================
_raw_tokens_env = os.getenv("BOT_TOKENS", "").strip()
if _raw_tokens_env:
    TOKENS = [t.strip() for t in _raw_tokens_env.split(",") if t.strip()]
else:
    TOKENS = [
        "8796515959:AAF4ysaMP-kuEIeLWkkML7IfZL3GQqIKqfw",

"8624347474:AAG0ukA1X9MtxmaPEC8hOi2A7hiAMSAcYec",

"8529094321:AAFFgIkERQFOlJIr9ArTOdb6LljJPUn3A-E",

"8674482385:AAHR884KKAC1fXPS_oTmYPXNX2ixmm_FKok",

"8028302160:AAESJXZhGyRRhmjo8_rAjbTbOTXy2RODyS0",

"8690356762:AAH6o23p_DO8ps9rSWt7FVayoBttt23sJgE",

"8712866775:AAFzKJOreS0sFhBS6yCK_Kb1-wlx_jKuiZo",

"7723915494:AAHxqFegzkzfqifb2NqacLb_zuzq59fqzls",

"8522602032:AAFl-idMxzYW8a1rtauYJe6tAVfHC-Vhdww",

"8840740349:AAGEj2XH-l3GEdBWY1QmiBbS018MwYEHBHo",

"8543037529:AAG04JxN9cwMsseJJpT-weaC_lEzoAeq3WM",

"8874615555:AAGyqeS6CNfFsb6lAlSUnmbYnQgzYkx7Mzk",

"8797643960:AAEfmCl9w9xeazCX7tKtAsvKei7wMiaEPKs"
    ]


# ==================== NC ENGINE (0.01s + SMART FLOOD GUARD) ====================
async def _fast_smart_nc_loop(bot, chat_id, base_text, counter_dict, bot_index, emojis, words, pattern):
    global NC_SPEED

    emoji_len = len(emojis)
    word_len = len(words)
    e_idx = random.randint(0, 1000) + bot_index * 100
    w_idx = random.randint(0, 1000) + bot_index * 100

    bot_cooldown_until = 0.0
    in_flight = False
    current_req_task = None

    if bot_index > 0 and NC_STAGGER > 0:
        await asyncio.sleep(min(0.05, bot_index * NC_STAGGER))

    async def _send_title(title_text: str):
        nonlocal in_flight, bot_cooldown_until
        global NC_SPEED
        try:
            await bot.set_chat_title(chat_id, title_text)
            counter_dict[chat_id] = counter_dict.get(chat_id, 0) + 1
            if NC_SPEED > NC_MIN_DELAY:
                NC_SPEED = max(NC_MIN_DELAY, round(NC_SPEED - 0.005, 4))
        except asyncio.CancelledError:
            pass
        except RetryAfter as e:
            wait_sec = float(getattr(e, "retry_after", 2)) + 0.25
            bot_cooldown_until = max(bot_cooldown_until, time.monotonic() + wait_sec)
            NC_SPEED = min(NC_MAX_ADAPTIVE_DELAY, round(max(NC_SPEED + 0.02, 0.03), 4))
        except Exception:
            await asyncio.sleep(0.02)
        finally:
            in_flight = False

    try:
        while True:
            now = time.monotonic()

            if now < bot_cooldown_until:
                await asyncio.sleep(min(bot_cooldown_until - now, 0.5))
                continue

            if not in_flight:
                in_flight = True
                emoji = emojis[e_idx % emoji_len]
                word = words[w_idx % word_len]
                text = pattern.format(
                    target=transform_nc_target(base_text),
                    text=base_text,
                    word=word,
                    emoji=emoji,
                )
                e_idx += 1
                w_idx += 1
                current_req_task = asyncio.create_task(_send_title(text))

            await asyncio.sleep(max(NC_MIN_DELAY, min(NC_SPEED, 0.05)))

    except asyncio.CancelledError:
        if current_req_task and not current_req_task.done():
            current_req_task.cancel()
        raise


async def _nc_mode_worker(bot, chat_id, base_text, counter_dict, bot_index, mode: str):
    cfg = NC_CONFIGS.get(mode, NC_CONFIGS["ncemo"])
    await _fast_smart_nc_loop(
        bot,
        chat_id,
        base_text,
        counter_dict,
        bot_index,
        cfg["emojis"],
        cfg["words"],
        cfg["pattern"],
    )


def _start_nc_tasks(chat_id: int, base: str, mode: str = "ncemo", active_label: str = None) -> int:
    _stop_chat_nc_tasks(chat_id)
    active_bots = ALL_BOTS[:max(1, BOTS_PER_BATCH)] if ALL_BOTS else []
    if not active_bots:
        return 0
    resolved_mode = mode if mode in NC_CONFIGS else "ncemo"
    label = active_label or NC_CONFIGS[resolved_mode]["label"]
    tasks = [
        asyncio.create_task(_nc_mode_worker(b, chat_id, base, nc_counters, idx, resolved_mode))
        for idx, b in enumerate(active_bots)
    ]
    nc_tasks[chat_id] = tasks
    ACTIVE_TASKS[chat_id] = label
    return len(tasks)


async def _handle_nc_command(update: Update, context: ContextTypes.DEFAULT_TYPE, mode: str, usage_cmd: str):
    if not context.args:
        return await update.message.reply_text(f"⚠️ ᴜꜱᴀɢᴇ: /{usage_cmd} <text>")
    base = " ".join(context.args)
    chat_id = update.message.chat_id
    label = NC_CONFIGS[mode]["label"]
    await set_persistent_task("nc", str(chat_id), {"mode": mode, "text": base, "label": label})
    count = _start_nc_tasks(chat_id, base, mode=mode, active_label=label) or 1
    await update.message.reply_text(f"✅ {base} — {label} ꜱᴛᴀʀᴛᴇᴅ ᴡɪᴛʜ {count} ʙᴏᴛ(ꜱ)!\n⚡ ᴜʟᴛʀᴀ ꜱᴘᴇᴇᴅ")


@only_sudo
async def nc_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "ncemo", "nc")


@only_sudo
async def rehannc1_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "rehannc1", "rehannc1")


@only_sudo
async def rehannc2_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "rehannc2", "rehannc2")


@only_sudo
async def rehannc3_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "rehannc3", "rehannc3")


@only_sudo
async def rehannc4_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "rehannc4", "rehannc4")


@only_sudo
async def rehannc5_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "rehannc5", "rehannc5")


@only_sudo
async def chudsukenc_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "chudsukenc", "chudsukenc")


@only_sudo
async def chutnc_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "chutnc", "chutnc")


@only_sudo
async def burzoxxnc_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "burzoxxnc", "burzoxxnc")


@only_sudo
async def ncemo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "ncemo", "ncemo")


@only_sudo
async def raidnc_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_nc_command(update, context, "raidnc", "raidnc")


@only_sudo
async def stopnc(update, context):
    if not update.effective_chat or not update.message:
        return
    chat_id = update.effective_chat.id
    await remove_persistent_task("nc", str(chat_id))
    stopped = _stop_chat_nc_tasks(chat_id)
    if stopped:
        await update.message.reply_text(f"🛑 ꜱᴛᴏᴘᴘᴇᴅ {stopped} ᴀᴄᴛɪᴠᴇ ɴᴄ ᴛᴀꜱᴋ(ꜱ)!")
        return

    recently_stopped = (time.time() - last_stopped_nc_at.get(chat_id, 0.0)) < 3.0
    if not recently_stopped:
        await update.message.reply_text("⚠️ ɪꜱ ᴄʜᴀᴛ ᴍᴇɪɴ ᴋᴏɪ ᴀᴄᴛɪᴠᴇ ɴᴄ ᴛᴀꜱᴋ ɴᴀʜɪ ᴄʜᴀʟ ʀᴀʜᴀ.")


# ==================== SPAM ====================
async def _spam_loop(bot, chat_id: int, text: str, key: str, bot_index: int):
    if bot_index > 0:
        await asyncio.sleep(min(0.2, bot_index * 0.05))
    try:
        while active_spam.get(key):
            try:
                await bot.send_message(chat_id=chat_id, text=text)
            except RetryAfter as e:
                await asyncio.sleep(float(getattr(e, "retry_after", 2)) + 0.25)
                continue
            except Exception:
                await asyncio.sleep(0.2)
            await asyncio.sleep(max(0.1, SPAM_DELAY))
    except asyncio.CancelledError:
        raise
    finally:
        active_spam.pop(key, None)


def _stop_chat_spam_tasks(chat_id: int) -> int:
    chat_prefix = f"{chat_id}:"
    removed = 0
    for key in list(active_spam.keys()):
        if key.startswith(chat_prefix):
            task = active_spam.pop(key, None)
            if task and hasattr(task, "cancel") and not task.done():
                task.cancel()
            removed += 1
    return removed


def _start_spam_tasks(chat_id: int, text: str) -> int:
    _stop_chat_spam_tasks(chat_id)
    active_bots = ALL_BOTS[:max(1, BOTS_PER_BATCH)] if ALL_BOTS else []
    if not active_bots:
        return 0
    started = 0
    ts = int(time.time() * 1000)
    for idx, b in enumerate(active_bots):
        key = f"{chat_id}:{idx}:{ts}"
        active_spam[key] = asyncio.create_task(_spam_loop(b, chat_id, text, key, idx))
        started += 1
    return started


@only_sudo
async def spam_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        return await update.message.reply_text("⚠️ ᴜꜱᴀɢᴇ: /spam <text>")
    text = " ".join(context.args).strip()
    chat_id = update.message.chat_id
    await set_persistent_task("spam", str(chat_id), {"text": text})
    started = _start_spam_tasks(chat_id, text) or 1
    await update.message.reply_text(f"✅ ꜱᴘᴀᴍ ꜱᴛᴀʀᴛᴇᴅ ᴡɪᴛʜ {started} ʙᴏᴛ(ꜱ)!")


@only_sudo
async def stopspam(update, context):
    chat_id = update.message.chat_id
    await remove_persistent_task("spam", str(chat_id))
    removed = _stop_chat_spam_tasks(chat_id)
    await update.message.reply_text(f"🛑 ꜱᴛᴏᴘᴘᴇᴅ {removed} ꜱᴘᴀᴍ ᴛᴀꜱᴋ(ꜱ).")


# ==================== RSLIDE / SLIDE / SWIPE ====================
async def rslide_loop(bot, chat_id: int, target_msg_id: int, bot_index: int):
    idx = random.randint(0, len(RSLIDE_MESSAGES) - 1) + bot_index
    if bot_index > 0:
        await asyncio.sleep(min(0.3, bot_index * 0.05))
    try:
        while True:
            msg_text = RSLIDE_MESSAGES[idx % len(RSLIDE_MESSAGES)]
            idx += 1
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=msg_text,
                    reply_to_message_id=target_msg_id,
                )
            except RetryAfter as e:
                await asyncio.sleep(float(getattr(e, "retry_after", 2)) + 0.25)
                continue
            except Exception:
                await asyncio.sleep(0.3)
            await asyncio.sleep(max(0.2, RSLIDE_DELAY))
    except asyncio.CancelledError:
        raise


def _start_rslide_tasks(chat_id: int, target_msg_id: int) -> int:
    _stop_chat_rslide_tasks(chat_id)
    active_bots = ALL_BOTS[:max(1, BOTS_PER_BATCH)] if ALL_BOTS else []
    if not active_bots:
        return 0
    tasks = [
        asyncio.create_task(rslide_loop(b, chat_id, target_msg_id, idx))
        for idx, b in enumerate(active_bots)
    ]
    rslide_tasks[chat_id] = tasks
    ACTIVE_TASKS[chat_id] = "rslide"
    return len(tasks)


@only_sudo
async def rslide(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.reply_to_message:
        return await update.message.reply_text("⚠️ ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴍᴇꜱꜱᴀɢᴇ ᴛᴏ ꜱᴛᴀʀᴛ ʀꜱʟɪᴅᴇ!")
    chat_id = update.message.chat_id
    target_msg_id = update.message.reply_to_message.message_id
    target_user = update.message.reply_to_message.from_user
    target_name = target_user.first_name if target_user else "Target"

    await set_persistent_task(
        "rslide",
        str(chat_id),
        {"target_msg_id": target_msg_id, "target_name": target_name},
    )
    _start_rslide_tasks(chat_id, target_msg_id)

    await update.message.reply_text(f"""╭───────ꪆৎ───────╮

✧ ʀꜱʟɪᴅᴇ ꪮꪀꜱꫀᴛ ☘️

✧ 𝐓ᴀʀɢᴇᴛ : {target_name}

╰───────ꪆৎ───────╯""")


@only_sudo
async def stoprslide(update, context):
    chat_id = update.message.chat_id
    await remove_persistent_task("rslide", str(chat_id))
    stopped = _stop_chat_rslide_tasks(chat_id)
    if stopped:
        await update.message.reply_text(f"🛑 ꜱᴛᴏᴘᴘᴇᴅ {stopped} ᴀᴄᴛɪᴠᴇ ʀꜱʟɪᴅᴇ ᴛᴀꜱᴋ(ꜱ)!")
    else:
        await update.message.reply_text("⚠️ ɪꜱ ᴄʜᴀᴛ ᴍᴇɪɴ ᴋᴏɪ ᴀᴄᴛɪᴠᴇ ʀꜱʟɪᴅᴇ ᴛᴀꜱᴋ ɴᴀʜɪ ᴄʜᴀʟ ʀᴀʜᴀ.")


@only_sudo
async def slide(update, context):
    if not update.message.reply_to_message:
        return await update.message.reply_text("⚠️ ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴜꜱᴇʀ ᴛᴏ ꜱᴛᴀʀᴛ ꜱʟɪᴅᴇ!")
    user = update.message.reply_to_message.from_user
    chat_id = update.message.chat_id
    info = {
        "chat": chat_id,
        "username": (user.username or "").lower(),
        "name": (user.first_name or "").lower(),
    }
    slide_triggers[user.id] = info
    await set_persistent_task("slide", str(user.id), info)
    try:
        await update.message.delete()
    except Exception:
        pass


@only_sudo
async def swipe(update, context):
    if not update.message.reply_to_message:
        return await update.message.reply_text("⚠️ ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴜꜱᴇʀ ᴛᴏ ꜱᴛᴀʀᴛ ꜱᴡɪᴘᴇ!")
    user = update.message.reply_to_message.from_user
    chat_id = update.message.chat_id
    info = {
        "chat": chat_id,
        "username": user.username or user.first_name,
        "username_lower": (user.username or "").lower(),
    }
    active_swipe[user.id] = info
    await set_persistent_task("swipe", str(user.id), info)
    try:
        await update.message.delete()
    except Exception:
        pass


@only_sudo
async def stopslide(update, context):
    chat_id = update.message.chat_id
    removed_ids = set()

    if update.message.reply_to_message and update.message.reply_to_message.from_user:
        target_uid = update.message.reply_to_message.from_user.id
        if target_uid in slide_triggers:
            del slide_triggers[target_uid]
            removed_ids.add(target_uid)
        if target_uid in active_swipe:
            del active_swipe[target_uid]
            removed_ids.add(target_uid)

    elif context.args:
        target = context.args[0].lstrip("@").strip().lower()

        for uid in list(slide_triggers.keys()):
            info = slide_triggers.get(uid)
            info_chat = info.get("chat") if isinstance(info, dict) else info
            info_user = info.get("username", "") if isinstance(info, dict) else ""
            if info_chat == chat_id and (str(uid).lower() == target or info_user == target):
                del slide_triggers[uid]
                removed_ids.add(uid)

        for uid in list(active_swipe.keys()):
            info = active_swipe.get(uid, {})
            uname = (info.get("username_lower") or info.get("username") or "").lower()
            if info.get("chat") == chat_id and (str(uid).lower() == target or uname == target):
                del active_swipe[uid]
                removed_ids.add(uid)

    else:
        for uid in list(slide_triggers.keys()):
            info = slide_triggers.get(uid)
            info_chat = info.get("chat") if isinstance(info, dict) else info
            if info_chat == chat_id:
                del slide_triggers[uid]
                removed_ids.add(uid)

        for uid in list(active_swipe.keys()):
            info = active_swipe.get(uid, {})
            if info.get("chat") == chat_id:
                del active_swipe[uid]
                removed_ids.add(uid)

    if removed_ids:
        for r_uid in removed_ids:
            await remove_persistent_task("slide", str(r_uid))
            await remove_persistent_task("swipe", str(r_uid))
        label = context.args[0] if context.args else ", ".join(str(x) for x in removed_ids)
        await update.message.reply_text(f"✅ OFF {label}")
    else:
        await update.message.reply_text("⚠️ ᴀᴄᴛɪᴠᴇ ꜱʟɪᴅᴇ/ꜱᴡɪᴘᴇ ɴᴀʜɪ ᴍɪʟᴀ (ʀᴇᴘʟʏ ᴋᴀʀᴏ, @username ᴅᴏ, ʏᴀ ᴜꜱᴇʀ ɪᴅ ᴅᴏ).")


# ==================== SPEED / UTILITY ====================
@only_sudo
async def setdelay(update, context):
    global NC_SPEED, BOTS_PER_BATCH
    if not context.args:
        return await update.message.reply_text(f"📊 NC:{NC_SPEED}s | BATCH:{BOTS_PER_BATCH}")
    try:
        if len(context.args) >= 1:
            d = float(context.args[0])
            if d >= NC_MIN_DELAY:
                NC_SPEED = d
        if len(context.args) >= 2:
            b = int(context.args[1])
            max_b = max(1, len(bots))
            if 1 <= b <= max_b:
                BOTS_PER_BATCH = b
        await update.message.reply_text(f"✅ NC:{NC_SPEED}s | Batch:{BOTS_PER_BATCH}")
    except Exception:
        pass


@only_sudo
async def speed(update, context):
    await update.message.reply_text(f"NC:{NC_SPEED}s | SPAM:{SPAM_DELAY}s | RSLIDE:{RSLIDE_DELAY}s | BATCH:{BOTS_PER_BATCH}")


@only_sudo
async def ping(update, context):
    s = time.time()
    m = await update.message.reply_text("🏓")
    await m.edit_text(f"🏓 {(time.time()-s)*1000:.0f}ms | {len(bots)} bots")


@only_sudo
async def alive(update, context):
    rslide_count = sum(len(v) for v in rslide_tasks.values())
    await update.message.reply_text(
        f"rehan ABBU V9.5\n"
        f"BOTS:{len(bots)}\n"
        f"NC:{len(nc_tasks)}\n"
        f"SPAM:{len(active_spam)}\n"
        f"SLIDE:{len(slide_triggers)}\n"
        f"RSLIDE:{rslide_count}\n"
        f"SWIPE:{len(active_swipe)}"
    )


@only_sudo
async def myid(update, context):
    await update.message.reply_text(f"🆔 {update.effective_user.id}")


@only_sudo
async def over_cmd(update, context):
    if not update.effective_chat or not update.effective_user or not update.message:
        return

    chat = update.effective_chat
    user = update.effective_user
    _register_group(chat)

    chat_name = getattr(chat, "title", None) or getattr(chat, "full_name", None) or str(chat.id)
    username = f"@{user.username}" if user.username else (user.full_name or str(user.id))
    now_str = datetime.now().strftime("%d-%m-%Y %H:%M:%S")

    text = (
        "╔═══════ ꪆৎ ═══════╗\n"
        "        ⪻ ᴏᴠᴇʀ ⪼\n"
        "╚═══════ ꪆৎ ═══════╝\n"
        f"🏷 Gʀᴏᴜᴘ : {chat_name}\n"
        f"👤 Bʏ     : {username}\n"
        f"🆔 Uɪᴅ    : `{user.id}`\n"
        f"🕒 Tɪᴍᴇ   : {now_str}\n"
        f"📍 Cʜᴀᴛɪᴅ : `{chat.id}`"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


@only_sudo
async def gctaken_cmd(update, context):
    if not update.message:
        return

    for cid_str in list(PERSISTENT_TASKS.get("nc", {}).keys()):
        try:
            cid = int(cid_str)
            if cid not in known_groups:
                known_groups[cid] = {"title": str(cid), "last_seen": 0}
        except Exception:
            pass
    for cid_str in list(PERSISTENT_TASKS.get("spam", {}).keys()):
        try:
            cid = int(cid_str)
            if cid not in known_groups:
                known_groups[cid] = {"title": str(cid), "last_seen": 0}
        except Exception:
            pass
    for cid_str in list(PERSISTENT_TASKS.get("rslide", {}).keys()):
        try:
            cid = int(cid_str)
            if cid not in known_groups:
                known_groups[cid] = {"title": str(cid), "last_seen": 0}
        except Exception:
            pass
    for info in list(PERSISTENT_TASKS.get("slide", {}).values()):
        if isinstance(info, dict) and "chat" in info:
            cid = info["chat"]
            if cid not in known_groups:
                known_groups[cid] = {"title": str(cid), "last_seen": 0}
    for info in list(PERSISTENT_TASKS.get("swipe", {}).values()):
        if isinstance(info, dict) and "chat" in info:
            cid = info["chat"]
            if cid not in known_groups:
                known_groups[cid] = {"title": str(cid), "last_seen": 0}

    for cid in list(nc_tasks.keys()) + list(rslide_tasks.keys()) + list(ACTIVE_TASKS.keys()):
        if cid not in known_groups:
            known_groups[cid] = {"title": str(cid), "last_seen": time.time()}

    if not known_groups:
        return await update.message.reply_text(
            "⚠️ ᴋᴏɪ ɢʀᴏᴜᴘ ᴛʀᴀᴄᴋ ɴᴀʜɪ ʜᴜᴀ ᴀʙʜɪ.\n"
            "ᴊɪꜱ ɢᴄ ᴍᴇɪɴ ʙᴏᴛꜱ ᴀᴄᴛɪᴠᴇ ʜᴀɪɴ ᴡᴀʜᴀɴ ᴋᴏɪ ᴄᴏᴍᴍᴀɴᴅ ᴄʜᴀʟᴀᴏ, ᴘʜɪʀ /gctaken ᴛʀʏ ᴋᴀʀᴏ."
        )

    bot = context.bot if context and context.bot else (bots[0] if bots else None)
    lines = []
    sorted_items = sorted(known_groups.items(), key=lambda x: x[1].get("last_seen", 0), reverse=True)

    for i, (cid, info) in enumerate(sorted_items, 1):
        title = info.get("title") or str(cid)
        if bot:
            try:
                chat_obj = await bot.get_chat(cid)
                if chat_obj and getattr(chat_obj, "title", None):
                    title = chat_obj.title
                    known_groups[cid]["title"] = title
                    known_groups[cid]["last_seen"] = time.time()
            except Exception:
                pass
        lines.append(f"{i}. {title}\n   └ ID: `{cid}`")

    header = (
        "╔═══════ ꪆৎ ═══════╗\n"
        "     ⪻ ɢᴄ ᴛᴀᴋᴇɴ ⪼\n"
        "╚═══════ ꪆৎ ═══════╝\n"
        f"📊 Total tracked: {len(known_groups)}\n\n"
    )
    body = "\n".join(lines)

    full = header + body
    if len(full) <= 4000:
        await update.message.reply_text(full, parse_mode="Markdown")
    else:
        chunk = header
        for line in lines:
            if len(chunk) + len(line) + 1 > 4000:
                await update.message.reply_text(chunk, parse_mode="Markdown")
                chunk = line + "\n"
            else:
                chunk += line + "\n"
        if chunk.strip():
            await update.message.reply_text(chunk, parse_mode="Markdown")


# ==================== SUDO MANAGEMENT ====================
async def resolve_target_user(update, context, allow_self_fallback=False):
    if update.message and update.message.reply_to_message and update.message.reply_to_message.from_user:
        u = update.message.reply_to_message.from_user
        name = u.full_name or (f"@{u.username}" if u.username else str(u.id))
        return u.id, name, None

    if context.args:
        raw = context.args[0].strip()
        if raw.lstrip("-").isdigit():
            uid = int(raw)
            try:
                member = await context.bot.get_chat_member(update.message.chat_id, uid)
                if member and member.user:
                    u = member.user
                    name = u.full_name or (f"@{u.username}" if u.username else str(u.id))
                    return u.id, name, None
            except Exception:
                pass
            return uid, str(uid), None

        username = raw.lstrip("@").strip()
        if username:
            try:
                chat_obj = await context.bot.get_chat(f"@{username}")
                if chat_obj and chat_obj.id:
                    name = getattr(chat_obj, "full_name", None) or getattr(chat_obj, "title", None) or f"@{username}"
                    return chat_obj.id, name, None
            except Exception:
                pass

            return None, f"@{username}", f"⚠️ @{username} ᴋᴏ ʀᴇꜱᴏʟᴠᴇ ɴᴀʜɪ ᴋɪʏᴀ ᴊᴀ ꜱᴀᴋᴀ (ʀᴇᴘʟʏ ᴋᴀʀᴋᴇ ᴛʀʏ ᴋᴀʀᴇɪɴ ʏᴀ ᴜꜱᴇʀ ɪᴅ ᴅᴇɪɴ)."

    if allow_self_fallback and update.effective_user:
        u = update.effective_user
        return u.id, u.full_name or str(u.id), None

    return None, None, "⚠️ ʀᴇᴘʟʏ ᴋᴀʀᴏ ʏᴀ @username / ᴜꜱᴇʀ ɪᴅ ᴅᴏ!"


@only_master
async def add_sudo(update, context):
    target_id, target_name, err = await resolve_target_user(update, context)
    if err or target_id is None:
        return await update.message.reply_text(err or "⚠️ ᴜꜱᴀɢᴇ: `/sudo <reply | @username | user_id>`", parse_mode="Markdown")

    SUDO_USERS.add(MASTER_ID)
    if target_id in SUDO_USERS:
        return await update.message.reply_text(f"ℹ️ {target_name} (`{target_id}`) ᴀʟʀᴇᴀᴅʏ ꜱᴜᴅᴏ ᴍᴇɪɴ ʜᴀɪ.", parse_mode="Markdown")

    SUDO_USERS.add(int(target_id))
    _save_sudo_users()
    await update.message.reply_text(f"✅ ꜱᴜᴅᴏ ᴀᴅᴅᴇᴅ: {target_name} (`{target_id}`)", parse_mode="Markdown")


@only_master
async def dlt_sudo(update, context):
    target_id, target_name, err = await resolve_target_user(update, context)
    if err or target_id is None:
        return await update.message.reply_text(err or "⚠️ ᴜꜱᴀɢᴇ: `/dltsudo <reply | @username | user_id>`", parse_mode="Markdown")

    if int(target_id) == MASTER_ID:
        return await update.message.reply_text("⚠️ ᴍᴀꜱᴛᴇʀ ɪᴅ ᴋᴏ ꜱᴜᴅᴏ ꜱᴇ ʀᴇᴍᴏᴠᴇ ɴᴀʜɪ ᴋɪʏᴀ ᴊᴀ ꜱᴀᴋᴛᴀ.")

    if int(target_id) not in SUDO_USERS:
        return await update.message.reply_text(f"⚠️ {target_name} (`{target_id}`) ꜱᴜᴅᴏ ʟɪꜱᴛ ᴍᴇɪɴ ɴᴀʜɪ ʜᴀɪ.", parse_mode="Markdown")

    SUDO_USERS.discard(int(target_id))
    _save_sudo_users()
    await update.message.reply_text(f"🗑️ ꜱᴜᴅᴏ ʀᴇᴍᴏᴠᴇᴅ: {target_name} (`{target_id}`)", parse_mode="Markdown")


@only_sudo
async def sudo_list(update, context):
    all_ids = sorted({MASTER_ID} | SUDO_USERS)
    lines = []
    bot = context.bot if context and context.bot else (bots[0] if bots else None)

    for uid in all_ids:
        tag = " (ᴍᴀꜱᴛᴇʀ)" if uid == MASTER_ID else ""
        display = None

        if bot:
            try:
                chat_obj = await bot.get_chat(uid)
                if chat_obj:
                    if getattr(chat_obj, "username", None):
                        display = f"@{chat_obj.username}"
                    else:
                        name = getattr(chat_obj, "full_name", None) or getattr(chat_obj, "first_name", None)
                        if name:
                            display = name
            except Exception:
                pass

            if not display and update.effective_chat:
                try:
                    member = await bot.get_chat_member(update.effective_chat.id, uid)
                    if member and member.user:
                        u = member.user
                        if u.username:
                            display = f"@{u.username}"
                        else:
                            display = u.full_name or u.first_name or None
                except Exception:
                    pass

        if display:
            lines.append(f"• {display} (`{uid}`){tag}")
        else:
            lines.append(f"• `{uid}`{tag}")

    header = "👑 *ꜱᴜᴅᴏ ᴜꜱᴇʀꜱ:*\n"
    await update.message.reply_text(header + "\n".join(lines), parse_mode="Markdown")


# ==================== ADMIN & MODERATION ====================
async def _apply_selected_admin_rights(bot, chat_id, user_id):
    kwargs = dict(
        chat_id=chat_id,
        user_id=user_id,
        is_anonymous=False,
        can_manage_chat=True,
        can_change_info=False,
        can_delete_messages=False,
        can_restrict_members=False,
        can_invite_users=True,
        can_pin_messages=True,
        can_promote_members=False,
        can_manage_video_chats=False,
    )
    try:
        await bot.promote_chat_member(**kwargs, can_manage_topics=True)
    except TypeError:
        await bot.promote_chat_member(**kwargs)


@only_sudo
async def promote(update, context):
    target_id, target_name, err = await resolve_target_user(update, context)
    if err or target_id is None:
        return await update.message.reply_text(err or "⚠️ ʀᴇᴘʟʏ ᴋᴀʀᴏ ʏᴀ @username ᴅᴏ!")
    try:
        await _apply_selected_admin_rights(context.bot, update.message.chat_id, target_id)
        await update.message.reply_text(
            f"✅ ᴘʀᴏᴍᴏᴛᴇᴅ: {target_name}\n"
            "• Invite Users via Link: ✅\n"
            "• Pin Messages: ✅\n"
            "• Edit Member Tags / Stories / Welcome / Live Streams: ✅ (Telegram UI)"
        )
    except Exception as e:
        await update.message.reply_text(f"❌ ᴘʀᴏᴍᴏᴛᴇ ғᴀɪʟ: {str(e)[:120]}")


@only_sudo
async def demote(update, context):
    target_id, target_name, err = await resolve_target_user(update, context)
    if err or target_id is None:
        return await update.message.reply_text(err or "⚠️ ʀᴇᴘʟʏ ᴋᴀʀᴏ ʏᴀ @username ᴅᴏ!")
    try:
        await context.bot.promote_chat_member(
            chat_id=update.message.chat_id,
            user_id=target_id,
            is_anonymous=False,
            can_manage_chat=False,
            can_change_info=False,
            can_delete_messages=False,
            can_restrict_members=False,
            can_invite_users=False,
            can_pin_messages=False,
            can_promote_members=False,
            can_manage_video_chats=False,
        )
        await update.message.reply_text(f"✅ ᴅᴇᴍᴏᴛᴇᴅ: {target_name}")
    except Exception as e:
        await update.message.reply_text(f"❌ ᴅᴇᴍᴏᴛᴇ ғᴀɪʟ: {str(e)[:120]}")


@only_sudo
async def kick(update, context):
    target_id, target_name, err = await resolve_target_user(update, context)
    if err or target_id is None:
        return await update.message.reply_text(err or "⚠️ ʀᴇᴘʟʏ ᴋᴀʀᴏ ʏᴀ @username ᴅᴏ!")
    try:
        await context.bot.ban_chat_member(update.message.chat_id, target_id)
        await context.bot.unban_chat_member(update.message.chat_id, target_id)
        await update.message.reply_text(f"✅ ᴋɪᴄᴋᴇᴅ: {target_name}")
    except Exception as e:
        await update.message.reply_text(f"❌ ᴋɪᴄᴋ ғᴀɪʟ: {str(e)[:120]}")


@only_sudo
async def ban(update, context):
    target_id, target_name, err = await resolve_target_user(update, context)
    if err or target_id is None:
        return await update.message.reply_text(err or "⚠️ ʀᴇᴘʟʏ ᴋᴀʀᴏ ʏᴀ @username ᴅᴏ!")
    try:
        await context.bot.ban_chat_member(update.message.chat_id, target_id)
        await update.message.reply_text(f"✅ ʙᴀɴɴᴇᴅ: {target_name}")
    except Exception as e:
        await update.message.reply_text(f"❌ ʙᴀɴ ғᴀɪʟ: {str(e)[:120]}")


@only_sudo
async def unban(update, context):
    target_id, target_name, err = await resolve_target_user(update, context)
    if err or target_id is None:
        return await update.message.reply_text(err or "⚠️ ʀᴇᴘʟʏ ᴋᴀʀᴏ ʏᴀ @username ᴅᴏ!")
    try:
        await context.bot.unban_chat_member(update.message.chat_id, target_id)
        await update.message.reply_text(f"✅ ᴜɴʙᴀɴɴᴇᴅ: {target_name}")
    except Exception as e:
        await update.message.reply_text(f"❌ ᴜɴʙᴀɴ ғᴀɪʟ: {str(e)[:120]}")


@only_sudo
async def mute(update, context):
    target_id, target_name, err = await resolve_target_user(update, context)
    if err or target_id is None:
        return await update.message.reply_text(err or "⚠️ ʀᴇᴘʟʏ ᴋᴀʀᴏ ʏᴀ @username ᴅᴏ!")
    try:
        await context.bot.restrict_chat_member(
            update.message.chat_id,
            target_id,
            ChatPermissions(can_send_messages=False),
        )
        await update.message.reply_text(f"✅ ᴍᴜᴛᴇᴅ: {target_name}")
    except Exception as e:
        await update.message.reply_text(f"❌ ᴍᴜᴛᴇ ғᴀɪʟ: {str(e)[:120]}")


@only_sudo
async def unmute(update, context):
    target_id, target_name, err = await resolve_target_user(update, context)
    if err or target_id is None:
        return await update.message.reply_text(err or "⚠️ ʀᴇᴘʟʏ ᴋᴀʀᴏ ʏᴀ @username ᴅᴏ!")
    try:
        await context.bot.restrict_chat_member(
            update.message.chat_id,
            target_id,
            ChatPermissions(
                can_send_messages=True,
                can_send_audios=True,
                can_send_documents=True,
                can_send_photos=True,
                can_send_videos=True,
                can_send_video_notes=True,
                can_send_voice_notes=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
            ),
        )
        await update.message.reply_text(f"✅ ᴜɴᴍᴜᴛᴇᴅ: {target_name}")
    except Exception as e:
        await update.message.reply_text(f"❌ ᴜɴᴍᴜᴛᴇ ғᴀɪʟ: {str(e)[:120]}")


@only_sudo
async def lock(update, context):
    try:
        await context.bot.set_chat_permissions(update.message.chat_id, ChatPermissions(can_send_messages=False))
        await update.message.reply_text("🔒 ʟᴏᴄᴋᴇᴅ!")
    except Exception as e:
        await update.message.reply_text(f"❌ ʟᴏᴄᴋ ғᴀɪʟ: {str(e)[:120]}")


@only_sudo
async def unlock(update, context):
    try:
        await context.bot.set_chat_permissions(
            update.message.chat_id,
            ChatPermissions(
                can_send_messages=True,
                can_send_audios=True,
                can_send_documents=True,
                can_send_photos=True,
                can_send_videos=True,
                can_send_video_notes=True,
                can_send_voice_notes=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
            ),
        )
        await update.message.reply_text("🔓 ᴜɴʟᴏᴄᴋᴇᴅ!")
    except Exception as e:
        await update.message.reply_text(f"❌ ᴜɴʟᴏᴄᴋ ғᴀɪʟ: {str(e)[:120]}")


def _format_uptime(seconds):
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


@only_sudo
async def uptime(update, context):
    up_str = _format_uptime(time.time() - BOT_START_TIME)
    await update.message.reply_text(f"⏱️ ᴜᴘᴛɪᴍᴇ: {up_str} | 🤖 ʙᴏᴛs: {len(bots)}")


# ==================== MULTI BOTS ====================
@only_master
async def addbots(update, context):
    await update.message.reply_text(f"🤖 ᴄᴏɴғɪɢᴜʀᴇᴅ ʙᴏᴛꜱ: {len(bots)}. ꜱᴇᴛ ʙᴏᴛ_ᴛᴏᴋᴇɴꜱ ᴇɴᴠ ᴠᴀʀ ᴛᴏ ᴀᴅᴅ ᴍᴏʀᴇ.")


@only_master
async def promoteallbots(update, context):
    p = 0
    for bot in bots:
        try:
            me = await bot.get_me()
            await context.bot.promote_chat_member(
                update.message.chat_id,
                me.id,
                can_manage_chat=True,
                can_delete_messages=True,
                can_restrict_members=True,
                can_promote_members=True,
                can_change_info=True,
                can_invite_users=True,
                can_pin_messages=True,
            )
            p += 1
            await asyncio.sleep(0.3)
        except Exception:
            pass
    await update.message.reply_text(f"✅ {p}/{len(bots)}")


@only_master
async def removeallbots(update, context):
    r = 0
    for bot in bots:
        try:
            me = await bot.get_me()
            await context.bot.ban_chat_member(update.message.chat_id, me.id)
            r += 1
            await asyncio.sleep(0.3)
        except Exception:
            pass
    await update.message.reply_text(f"✅ {r}/{len(bots)}")


@only_master
async def leave(update, context):
    l = 0
    for bot in bots:
        try:
            await bot.leave_chat(update.message.chat_id)
            l += 1
            await asyncio.sleep(0.3)
        except Exception:
            pass
    await update.message.reply_text(f"✅ {l}/{len(bots)}")


@only_sudo
async def showallbots(update, context):
    bl = ""
    for i, bot in enumerate(bots):
        try:
            me = await bot.get_me()
            bl += f"{i+1}. @{me.username} 🟢\n"
        except Exception:
            bl += f"{i+1}. ❌\n"
    await update.message.reply_text(f"BOTS:\n{bl}")


# ==================== MENU SETTERS ====================
@only_sudo
async def setmenupic(update, context):
    if not update.message.reply_to_message or not update.message.reply_to_message.photo:
        return await update.message.reply_text("⚠️ ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴘʜᴏᴛᴏ ᴛᴏ ꜱᴇᴛ ᴀꜱ ᴍᴇɴᴜ ɪᴍᴀɢᴇ!")

    photo = update.message.reply_to_message.photo[-1]
    file = await context.bot.get_file(photo.file_id)
    await file.download_to_drive(MENU_PHOTO_PATH)

    await update.message.reply_text("✅ Menu PHOTO saved! Use /menu to see.")


@only_sudo
async def setmenuvid(update, context):
    if not update.message.reply_to_message or not update.message.reply_to_message.video:
        return await update.message.reply_text("⚠️ ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴠɪᴅᴇᴏ ᴛᴏ ꜱᴇᴛ ᴀꜱ ᴍᴇɴᴜ ᴠɪᴅᴇᴏ!")

    video = update.message.reply_to_message.video
    file = await context.bot.get_file(video.file_id)
    await file.download_to_drive(MENU_VIDEO_PATH)

    await update.message.reply_text("✅ Menu VIDEO saved! Use /menu to see.")


# ==================== MENU ====================
MENU_TEXT = """
╔═══════════════════╗
   ⟨⟨───𝐑ꫀʜᴀɴ⪻ 🕸️ ⪼───⟩⟩

         « 𝐑ꫀʜᴀɴ Ꮗιηs <3 👑 »
╚═══════════════════╝
      ✦ « ʀᴇʜᴀɴ ʙᴀᴀᴘ ᴠ9 » ✦

╔═══════ ꪆৎ ═══════╗
       ⪻ ᴀᴛᴛᴀᴄᴋꜱ ⪼
╚═══════ ꪆৎ ═══════╝
  ꪆৎ /ꪀᥴ <ᴛꫀхᴛ>
  │  ╰─ /ꪀᥴꫀᴍꪮ <ᴛꫀхᴛ>
  ꪆৎ /ʀᴀɪᴅꪀᥴ <ᴛꫀхᴛ>
  │   /ꜱᴛꪮᴘꪀᥴ
  ꪆৎ /ʀꫀʜᴀɴꪀᥴ𝟷 /ʀꫀʜᴀɴꪀᥴ𝟸 
    ╰─ /ʀꫀʜᴀɴꪀᥴ𝟹 /ʙᴜʀᴢꪮxxꪀᥴ
  │  ╰─ /ʀꫀʜᴀɴꪀᥴ𝟺 /ʀꫀʜᴀɴꪀᥴ𝟻
  ꪆৎ /ᴄʜᴜᴅꜱᴜᴋꫀꪀᥴ /ᴄʜᴜᴛꪀᥴ 

╔═════════ ꪆৎ ══════╗
       ⪻ ꜱʟɪᴅꫀ / ꜱᴡɪᴘꫀ ⪼
╚═════════ ꪆৎ ══════╝
  ꪆৎ /ꜱʟɪᴅꫀ [ʀꫀᴘʟʏ]
  │  ╰─ /ꜱᴡɪᴘꫀ [ʀꫀᴘʟʏ]
  ꪆৎ /ʀꜱʟɪᴅꫀ [ʀꫀᴘʟʏ]
  │  ╰─ /ꜱᴛꪮᴘʀꜱʟɪᴅꫀ
  │    ╰─ /ꜱᴘᴀᴍ <ᴛꫀхᴛ>
  ꪆৎ /ꜱᴛꪮᴘꜱʟɪᴅꫀ @ᴜꜱꫀʀ

╔═══════ ꪆৎ ═══════╗
        ⪻ ᴀᴅᴍɪꪀ ⪼
╚═══════ ꪆৎ ═══════╝
  ꪆৎ /ᴘʀꪮᴍꪮᴛꫀᴀʟʟ
  │  ╰─ /ᴅꫀᴍꪮᴛꫀᴀʟʟ

╔═══════ ꪆৎ ═══════╗
     ⪻ ᴍꪮᴅ ⪼
╚═══════ ꪆৎ ═══════╝
  ꪆৎ /ᴋɪᥴᴋ /ʙᴀꪀ /ᴜꪀʙᴀꪀ
  │  ╰─ /ᴍᴜᴛꫀ /ᴜꪀᴍᴜᴛꫀ
  ꪆৎ /ʟꪮᥴᴋ /ᴜꪀʟꪮᥴᴋ
  │  ╰─ /ᴘʀꪮᴍꪮᴛꫀ [@ᴜꜱꫀʀ|ʀꫀᴘʟʏ]

╔═══════ ꪆৎ ══════╗
      ⪻ ʙꪮᴛꜱ ⪼
╚═══════ ꪆৎ ══════╗
  ꪆৎ /ᴀᴅᴅʙꪮᴛꜱ
  │  ╰─ /ᴘʀꪮᴍꪮᴛꫀᴀʟʟʙꪮᴛꜱ
  ꪆৎ /ʀꫀᴍꪮᴠꫀᴀʟʟʙꪮᴛꜱ
  │  ╰─ /ʟꫀᴀᴠꫀ /ꜱʜꪮᴡᴀʟʟʙꪮᴛꜱ

╔═══════ ꪆৎ ═══════╗
       ⪻ ᴜᴛɪʟɪᴛʏ ⪼
╚═══════ ꪆৎ ═══════╝
  ꪆৎ /ꜱꫀᴛᴅꫀʟᴀʏ <s> <ʙᴀᴛᴄʜ>
  │  ╰─ /ꜱᴜᴅꪮ /ᴅʟᴛꜱᴜᴅꪮ
  ꪆৎ /ᴏᴠᴇʀ
  │  ╰─ /ɢᴄᴛᴀᴋᴇɴ

╔═══════ ꪆৎ ══════╗
      ⪻ ꜱᴛꪮᴘ ⪼
╚═══════ ꪆৎ ═══════╝
  ꪆৎ /ꜱᴛꪮᴘꪀᥴ /ꜱᴛꪮᴘꜱᴘᴀᴍ
  │  ╰─ /ꜱᴛꪮᴘʀꜱʟɪᴅꫀ
  ꪆৎ /ꜱᴛꪮᴘᴀʟʟ
  │  ╰─ /ᴍᴀꜱᴛꫀʀᴋɪʟʟ

╔═══════════════════╗
    ⟨⟨--𝐑ꫀʜᴀɴ ~ ⪻ 🎀 ⪼--⟩⟩
╚═══════════════════╝
"""


@only_sudo
async def menu(update, context):
    if os.path.exists(MENU_VIDEO_PATH) and os.path.getsize(MENU_VIDEO_PATH) > 0:
        try:
            with open(MENU_VIDEO_PATH, "rb") as v:
                await update.message.reply_video(
                    video=v,
                    caption=" ⟨⟨ --𝐑ꫀʜᴀɴ ~ ⪻⪻ 🎀 ⪼-⟩⟩ /cmd",
                )
            return
        except Exception:
            pass

    if os.path.exists(MENU_PHOTO_PATH) and os.path.getsize(MENU_PHOTO_PATH) > 0:
        try:
            with open(MENU_PHOTO_PATH, "rb") as p:
                await update.message.reply_photo(
                    photo=p,
                    caption=" ⟨⟨ --𝐑ꫀʜᴀɴ ~ ⪻⪻ 🎀 ⪼-⟩⟩ /cmd",
                )
            return
        except Exception:
            pass

    await update.message.reply_text(MENU_TEXT)


@only_sudo
async def cmd(update, context):
    await update.message.reply_text(MENU_TEXT)


@only_sudo
async def start(update, context):
    await menu(update, context)


@only_sudo
async def help(update, context):
    await menu(update, context)


# ==================== STOP ====================
@only_sudo
async def stopall(update, context):
    chat_id = update.message.chat_id
    chat_id_str = str(chat_id)
    await clear_persistent_chat_tasks(chat_id)

    snc = _stop_chat_nc_tasks(chat_id)
    snc += sum(1 for s in list(active_nc.keys()) if s.startswith(chat_id_str) and (active_nc.pop(s, None) or True))

    ssp = _stop_chat_spam_tasks(chat_id)
    srs = _stop_chat_rslide_tasks(chat_id)

    ssl = 0
    for uid in list(slide_triggers.keys()):
        info = slide_triggers.get(uid)
        info_chat = info.get("chat") if isinstance(info, dict) else info
        if info_chat == chat_id:
            del slide_triggers[uid]
            ssl += 1

    ssw = 0
    for uid in list(active_swipe.keys()):
        info = active_swipe.get(uid, {})
        if info.get("chat") == chat_id:
            del active_swipe[uid]
            ssw += 1

    await update.message.reply_text(
        f"💀𝘴ᴛꪮᴘᴘꫀᴅ! NC:{snc} SPAM:{ssp} RSLIDE:{srs} SLIDE:{ssl} SWIPE:{ssw}"
    )


@only_master
async def masterkill(update, context):
    await clear_all_persistent_tasks()
    for cid in list(nc_tasks.keys()):
        _stop_chat_nc_tasks(cid)
    for cid in list(rslide_tasks.keys()):
        _stop_chat_rslide_tasks(cid)
    for task in active_nc.values():
        if task and not task.done():
            task.cancel()
    for task in active_spam.values():
        if task and hasattr(task, "cancel") and not task.done():
            task.cancel()
    active_nc.clear()
    active_spam.clear()
    active_swipe.clear()
    slide_triggers.clear()
    rslide_tasks.clear()
    await update.message.reply_text("💀𝙈𝘼𝙎𝙏𝙀𝙍𝙆𝙄𝙇𝙇 - 𝘼𝙇𝙇 𝙎𝙏𝙊𝙋𝙋𝙀𝘿!")


# ==================== RESTORE PERSISTENT TASKS ====================
async def restore_persistent_tasks() -> None:
    async with _tasks_file_lock:
        snapshot = {
            "nc": dict(PERSISTENT_TASKS.get("nc", {})),
            "spam": dict(PERSISTENT_TASKS.get("spam", {})),
            "rslide": dict(PERSISTENT_TASKS.get("rslide", {})),
            "slide": dict(PERSISTENT_TASKS.get("slide", {})),
            "swipe": dict(PERSISTENT_TASKS.get("swipe", {})),
        }

    restored_summary = []

    nc_count = 0
    for cid_str, cfg in snapshot["nc"].items():
        if not isinstance(cfg, dict):
            continue
        try:
            cid = int(cid_str)
            base_text = str(cfg.get("text") or "").strip()
            mode = str(cfg.get("mode") or "ncemo")
            label = str(cfg.get("label") or mode)
            if base_text and _start_nc_tasks(cid, base_text, mode=mode, active_label=label) > 0:
                nc_count += 1
        except Exception as e:
            print(f"Restore NC error ({cid_str}): {e}")
    if nc_count:
        restored_summary.append(f"NC:{nc_count}")

    spam_count = 0
    for cid_str, cfg in snapshot["spam"].items():
        if not isinstance(cfg, dict):
            continue
        try:
            cid = int(cid_str)
            text = str(cfg.get("text") or "").strip()
            if text and _start_spam_tasks(cid, text) > 0:
                spam_count += 1
        except Exception as e:
            print(f"Restore SPAM error ({cid_str}): {e}")
    if spam_count:
        restored_summary.append(f"SPAM:{spam_count}")

    rslide_count = 0
    for cid_str, cfg in snapshot["rslide"].items():
        if not isinstance(cfg, dict):
            continue
        try:
            cid = int(cid_str)
            msg_id = int(cfg.get("target_msg_id") or 0)
            if msg_id and _start_rslide_tasks(cid, msg_id) > 0:
                rslide_count += 1
        except Exception as e:
            print(f"Restore RSLIDE error ({cid_str}): {e}")
    if rslide_count:
        restored_summary.append(f"RSLIDE:{rslide_count}")

    slide_count = 0
    for uid_str, info in snapshot["slide"].items():
        if isinstance(info, dict) and "chat" in info:
            try:
                slide_triggers[int(uid_str)] = info
                slide_count += 1
            except Exception:
                pass
    if slide_count:
        restored_summary.append(f"SLIDE:{slide_count}")

    swipe_count = 0
    for uid_str, info in snapshot["swipe"].items():
        if isinstance(info, dict) and "chat" in info:
            try:
                active_swipe[int(uid_str)] = info
                swipe_count += 1
            except Exception:
                pass
    if swipe_count:
        restored_summary.append(f"SWIPE:{swipe_count}")

    if restored_summary:
        print("♻️ Restored persistent tasks:", ", ".join(restored_summary))


# ==================== MESSAGE HANDLER ====================
async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message:
        return
    uid = update.effective_user.id
    cid = update.effective_chat.id

    if update.effective_chat:
        _register_group(update.effective_chat)

    if uid in active_swipe:
        si = active_swipe[uid]
        if si.get("chat") == cid:
            reply = random.choice(SWIPE_REPLIES).format(si.get("username", uid))
            try:
                await update.message.reply_text(reply)
            except Exception:
                pass

    if uid in slide_triggers:
        st = slide_triggers[uid]
        st_chat = st.get("chat") if isinstance(st, dict) else st
        if st_chat == cid:
            un = update.effective_user.username or uid
            reply = random.choice(SWIPE_REPLIES).format(un)
            try:
                await update.message.reply_text(reply)
            except Exception:
                pass


# ==================== BUILD APP ====================
def build_app(token):
    app = Application.builder().token(token).build()

    app.add_handler(CommandHandler("nc", nc_cmd))
    app.add_handler(CommandHandler("rehannc1", rehannc1_cmd))
    app.add_handler(CommandHandler("rehannc2", rehannc2_cmd))
    app.add_handler(CommandHandler("rehannc3", rehannc3_cmd))
    app.add_handler(CommandHandler("rehannc4", rehannc4_cmd))
    app.add_handler(CommandHandler("rehannc5", rehannc5_cmd))
    app.add_handler(CommandHandler("chudsukenc", chudsukenc_cmd))
    app.add_handler(CommandHandler("chutnc", chutnc_cmd))
    app.add_handler(CommandHandler("burzoxxnc", burzoxxnc_cmd))
    app.add_handler(CommandHandler("ncemo", ncemo_cmd))
    app.add_handler(CommandHandler("raidnc", raidnc_cmd))
    app.add_handler(CommandHandler("stopnc", stopnc))
    app.add_handler(CommandHandler("spam", spam_cmd))
    app.add_handler(CommandHandler("stopspam", stopspam))
    app.add_handler(CommandHandler("rslide", rslide))
    app.add_handler(CommandHandler("stoprslide", stoprslide))
    app.add_handler(CommandHandler("slide", slide))
    app.add_handler(CommandHandler("stopslide", stopslide))
    app.add_handler(CommandHandler("swipe", swipe))
    app.add_handler(CommandHandler("setdelay", setdelay))
    app.add_handler(CommandHandler("speed", speed))
    app.add_handler(CommandHandler("sudo", add_sudo))
    app.add_handler(CommandHandler("dltsudo", dlt_sudo))
    app.add_handler(CommandHandler("sudolist", sudo_list))
    app.add_handler(CommandHandler("ping", ping))
    app.add_handler(CommandHandler("uptime", uptime))
    app.add_handler(CommandHandler("alive", alive))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("over", over_cmd))
    app.add_handler(CommandHandler("gctaken", gctaken_cmd))
    app.add_handler(CommandHandler("promote", promote))
    app.add_handler(CommandHandler("demote", demote))
    app.add_handler(CommandHandler("kick", kick))
    app.add_handler(CommandHandler("ban", ban))
    app.add_handler(CommandHandler("unban", unban))
    app.add_handler(CommandHandler("mute", mute))
    app.add_handler(CommandHandler("unmute", unmute))
    app.add_handler(CommandHandler("lock", lock))
    app.add_handler(CommandHandler("unlock", unlock))
    app.add_handler(CommandHandler("addbots", addbots))
    app.add_handler(CommandHandler("promoteallbots", promoteallbots))
    app.add_handler(CommandHandler("removeallbots", removeallbots))
    app.add_handler(CommandHandler("leave", leave))
    app.add_handler(CommandHandler("showallbots", showallbots))
    app.add_handler(CommandHandler("setmenupic", setmenupic))
    app.add_handler(CommandHandler("setmenuvid", setmenuvid))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("cmd", cmd))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help))
    app.add_handler(CommandHandler("stopall", stopall))
    app.add_handler(CommandHandler("masterkill", masterkill))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, message_handler))

    return app


# ==================== MAIN ====================
async def main():
    global apps, bots, ALL_BOTS

    print("\n" + "=" * 60)
    print(" REHAN ABBU V9.5 CLEANED EDITION 🔥 ")
    print(f" NC: {NC_DELAY}s | SPAM: {SPAM_DELAY}s | RSLIDE: {RSLIDE_DELAY}s | BATCH: {BOTS_PER_BATCH}")
    print("=" * 60)

    if not TOKENS:
        raise RuntimeError("BOT_TOKENS environment variable is empty. Add one or more valid bot tokens.")

    for token in TOKENS:
        try:
            app = build_app(token)
            apps.append(app)
            bots.append(app.bot)
            await app.initialize()
            await app.start()
            await app.updater.start_polling()
            print(f"✅ {token[:15]}...")
        except Exception as e:
            print(f"❌ {str(e)[:50]}")

    ALL_BOTS = bots
    await restore_persistent_tasks()
    print(f"\n🔥 {len(bots)} Bots Online - READY!")
    print("=" * 60 + "\n")

    await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nsᴛᴏᴘᴘᴇᴅ👾 !")