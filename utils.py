import asyncio
import datetime
import json
import logging
import os
import queue
import random
import sqlite3
import time
from zoneinfo import ZoneInfo

import discord
from discord import Interaction, app_commands

from llm import ask_llm

logger = logging.getLogger("utils")

# Constants
XP_COOLDOWN = 30
VC_COOLDOWN = 600
LLM_COOLDOWN = 15
SLOW_RESPONSE_THRESHOLD = 30
STATS_LOG_FILE = "stats_history.json"
TOPGG_TOKEN = os.getenv("TOPGG_TOKEN")
DBL_TOKEN = os.getenv("DBL_TOKEN")
VOTE_BOOST_MULTIPLIER = 2.0
VOTE_BOOST_DURATION = 14400
VOTE_BOOST_WEEKEND_DURATION = 21600
# Every list below grants the same reward. Display order matters (top.gg
# first); keep in sync with the vote links in the website templates.
# The emoji is the bot emoji (name, id) for each list.
VOTE_LINKS = (
    ("Top.gg", "https://top.gg/bot/1442229230384709752/vote", ("topgg", 1562055047422935040)),
    ("Discord List", "https://discordlist.gg/bot/1442229230384709752/vote", ("discordlist", 1562055045984424056)),
)
VOTE_PRIMARY_LINK = "https://voidwave.xangey.dev/voters"

# Each list has its own per-user vote cooldown; the timers are tracked
# separately in vote_site_history so /vote and the reminder DMs can show
# what is ready and when the next list frees up.
VOTE_SITE_COOLDOWN = 12 * 3600

# Commands that show the "you should vote" nudge button when the user can vote.
# Commands that bring their own buttons (games, music, help, ...) are excluded
# on purpose so the extra button never fights their view.
VOTE_NUDGE_COMMANDS = frozenset({
    "8ball", "ai", "animal", "calc", "fact", "feedback", "flip", "github",
    "kirkify", "level", "ping", "profile", "quote", "random", "rate",
    "uptime", "userinfo",
})


def vote_nudge(user_id, now=None):
    """Return {"site", "url", "emoji"} for a list the user can vote on right now,
    else None when every list is still cooling down.

    Uses the same per-list 12 hour cooldown as /vote, so a user is nudged
    whenever at least one list has freed up, first-time voter or not."""
    now = time.time() if now is None else now
    for name, url, ready_at in vote_site_status(user_id, now):
        if ready_at is None:
            emoji = vote_site_emoji(name)
            return {"site": name, "url": url, "emoji": emoji}
    return None


def vote_site_emoji(name):
    """Custom bot emoji for a vote list, or None if it has none."""
    for site_name, _url, emoji in VOTE_LINKS:
        if site_name == name:
            return emoji
    return None


def vote_site_rows(user_id):
    """Last vote timestamp per list for this user, keyed by display name."""
    conn = get_db()
    try:
        try:
            rows = conn.execute(
                "SELECT source, voted_at FROM vote_site_history WHERE user_id=?", (user_id,)
            ).fetchall()
        except sqlite3.OperationalError:
            # table appears once the bot or a webhook has run since upgrading
            rows = []
    finally:
        conn.close()
    return {row["source"]: row["voted_at"] for row in rows}


def vote_site_status(user_id, now=None):
    """Per-list vote availability: [(name, url, ready_at or None)], ready_at
    being the unix second the list frees up, None meaning ready right now."""
    now = time.time() if now is None else now
    history = vote_site_rows(user_id)
    status = []
    for name, url, _emoji in VOTE_LINKS:
        voted_at = history.get(name)
        ready_at = None
        if voted_at and voted_at + VOTE_SITE_COOLDOWN > now:
            ready_at = voted_at + VOTE_SITE_COOLDOWN
        status.append((name, url, ready_at))
    return status


def vote_next_ready_at(user_id, now=None):
    """Unix second the soonest list frees up, or None if every list is ready."""
    now = time.time() if now is None else now
    ready = [ready_at for _, _, ready_at in vote_site_status(user_id, now) if ready_at]
    return min(ready) if ready else None


# Cosmetic voter badges by lifetime votes; keep in sync with app.py VOTE_BADGE_TIERS.
VOTE_BADGES = (
    (100, "🥇 Gold Voter"),
    (25, "🥈 Silver Voter"),
    (5, "🥉 Bronze Voter"),
)


def vote_badge_label(vote_count):
    """Badge label for a lifetime vote count, or None below the first tier."""
    for threshold, label in VOTE_BADGES:
        if vote_count >= threshold:
            return label
    return None


def vote_badge_progress(vote_count):
    """Next badge tier as {"label", "threshold", "remaining"}, or None at the top."""
    for threshold, label in reversed(VOTE_BADGES):
        if vote_count < threshold:
            return {
                "label": label,
                "threshold": threshold,
                "remaining": threshold - vote_count,
            }
    return None


def disable_vote_reminders(user_id):
    """Remove a user's /vote-remind opt-in. True when a row was deleted."""
    conn = get_db()
    try:
        try:
            cur = conn.execute("DELETE FROM vote_reminders WHERE user_id=?", (user_id,))
            conn.commit()
            return cur.rowcount > 0
        except sqlite3.OperationalError:
            return False
    finally:
        conn.close()


def vote_player_info(user_id, now=None):
    """Badge, lifetime votes and (unbroken) streak for a user."""
    now = time.time() if now is None else now
    info = {"vote_count": 0, "badge": None, "streak": 0, "longest_streak": 0}
    conn = get_db()
    try:
        try:
            boost = conn.execute(
                "SELECT vote_count FROM vote_boosts WHERE user_id=?", (user_id,)
            ).fetchone()
            streak_row = conn.execute(
                "SELECT current_streak, longest_streak, last_day FROM vote_streaks WHERE user_id=?",
                (user_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            boost = streak_row = None
    finally:
        conn.close()
    count = (boost["vote_count"] or 0) if boost else 0
    info["vote_count"] = count
    info["badge"] = vote_badge_label(count)
    if streak_row:
        today = int(now // 86400)
        # a streak only survives if the last vote was today or yesterday
        if streak_row["last_day"] in (today, today - 1):
            info["streak"] = streak_row["current_streak"] or 0
        info["longest_streak"] = streak_row["longest_streak"] or 0
    return info

# Shared state
startup = time.time()
last_llm = {}
llm_queue = asyncio.Queue(maxsize=10)
llm_queue_size = []
ai_processing = False
ai_tip_sent = set()
last_xp = {}
last_vc = {}
http_session = None
admin_event_queue = queue.SimpleQueue()


def get_db():
    conn = sqlite3.connect("database.db")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


USER_DATA_TABLES = (
    "users",
    "user_ratings",
    "vote_boosts",
    "vote_reminders",
    "vote_site_history",
    "vote_streaks",
    "vote_monthly",
    "pending_dms",
    "pending_vote_announcements",
    "user_prefs",
    "reminders",
    "giveaway_entries",
    "playlists",
    "user_stats_daily",
    "user_blocks",
    "admin_events",
)

USER_DATA_LOG_FILES = ("command_logs.txt", "admin.log")


def _redact_user_from_logs(user_id):
    needle = str(user_id)
    for path in USER_DATA_LOG_FILES:
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            kept = [line for line in lines if needle not in line]
            if len(kept) == len(lines):
                continue
            tmp = f"{path}.purge.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(kept)
            os.replace(tmp, path)
        except OSError:
            pass


def prune_user_text_logs(days=30):
    cutoff = datetime.datetime.now() - datetime.timedelta(days=days)
    for path in USER_DATA_LOG_FILES:
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            kept = []
            for line in lines:
                try:
                    ts = datetime.datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    kept.append(line)
                    continue
                if ts >= cutoff:
                    kept.append(line)
            if len(kept) == len(lines):
                continue
            tmp = f"{path}.prune.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(kept)
            os.replace(tmp, path)
        except OSError:
            pass


def _delete_user_rows(conn, user_id):
    counts = {}
    try:
        playlist_ids = [row[0] for row in conn.execute("SELECT id FROM playlists WHERE user_id=?", (user_id,))]
    except sqlite3.OperationalError:
        playlist_ids = []
    for table in USER_DATA_TABLES:
        try:
            cur = conn.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))
        except sqlite3.OperationalError:
            continue
        counts[table] = max(0, cur.rowcount)
    if playlist_ids:
        marks = ",".join("?" * len(playlist_ids))
        cur = conn.execute(f"DELETE FROM playlist_tracks WHERE playlist_id IN ({marks})", playlist_ids)
        counts["playlist_tracks"] = max(0, cur.rowcount)
    return counts


def purge_user_data(user_id, conn=None, redact_logs=True):
    """Delete everything stored about a user, across every table and log file.

    A tombstone is kept so the purge is re-applied if an old backup is restored.
    Returns a dict of table -> row counts deleted.
    """
    owns_conn = conn is None
    if owns_conn:
        conn = get_db()
    try:
        counts = _delete_user_rows(conn, user_id)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO deleted_users (user_id, deleted_at) VALUES (?, ?)",
                (user_id, int(time.time())),
            )
        except sqlite3.OperationalError:
            pass
        conn.commit()
    finally:
        if owns_conn:
            conn.close()
    for cache in (last_xp, last_vc):
        for key in [key for key in cache if key[1] == user_id]:
            cache.pop(key, None)
    if redact_logs:
        _redact_user_from_logs(user_id)
    return counts


def reapply_user_deletions():
    """Re-run stored purges, e.g. after a database backup is restored."""
    try:
        conn = get_db()
        rows = conn.execute("SELECT user_id FROM deleted_users").fetchall()
        conn.close()
    except sqlite3.OperationalError:
        rows = []
    for row in rows:
        purge_user_data(row["user_id"])
    prune_admin_events()
    prune_user_text_logs()


_PREF_COLUMNS = {
    "ai_enabled": "BOOLEAN",
    "default_hidden": "BOOLEAN",
    "music_source": "TEXT",
    "music_autoplay": "BOOLEAN",
    "music_volume": "INTEGER",
    "music_autopick": "BOOLEAN",
    "remind_channel": "INTEGER",
    "remind_time": "TEXT",
    "remind_tz": "TEXT",
    "remind_recurring": "TEXT",
    "ai_language": "TEXT",
}


def get_user_pref(user_id, column):
    """Return a single user_prefs value (None when unset). Column is whitelisted."""
    if column not in _PREF_COLUMNS:
        raise ValueError(f"Unknown user pref: {column}")
    try:
        conn = get_db()
        try:
            row = conn.execute(f"SELECT {column} FROM user_prefs WHERE user_id = ?", (user_id,)).fetchone()
            return row[column] if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def set_user_pref(user_id, **values):
    """Upsert columns into user_prefs; only the given columns are touched."""
    for key in values:
        if key not in _PREF_COLUMNS:
            raise ValueError(f"Unknown user pref: {key}")
    if not values:
        return
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    updates = ", ".join(f"{key} = excluded.{key}" for key in values)
    conn = get_db()
    try:
        conn.execute(
            f"INSERT INTO user_prefs (user_id, {columns}) VALUES (?, {placeholders}) "
            f"ON CONFLICT(user_id) DO UPDATE SET {updates}",
            (user_id, *values.values()),
        )
        conn.commit()
    finally:
        conn.close()


async def resolve_hidden(user_id, hidden):
    """Resolve a command's hidden flag: explicit override wins, else the user pref."""
    if hidden is not None:
        return bool(hidden)
    return bool(await asyncio.to_thread(get_user_pref, user_id, "default_hidden"))


BLOCK_FEATURES = ("ai", "feedback", "leveling", "vc", "commands", "music")


def get_block(user_id, feature):
    try:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT blocked_at, expires_at, note FROM user_blocks WHERE user_id=? AND feature=? "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (user_id, feature, int(time.time()))
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def is_blocked(user_id, feature):
    return get_block(user_id, feature) is not None


def block_reply(user_id, feature, action):
    block = get_block(user_id, feature)
    lines = [f"You are blocked from {action}."]
    if block:
        if block["expires_at"] is not None:
            lines.append(f"> This block lifts in <t:{block['expires_at']}:R>")
        if block.get("note"):
            lines.append(f"> Reason: {block['note']}")
    return "\n".join(lines)


def qotd_now(tz_name=None):
    if tz_name:
        try:
            return datetime.datetime.now(ZoneInfo(tz_name))
        except Exception:
            pass
    return datetime.datetime.now(datetime.timezone.utc)


def qotd_tz_label(tz_name=None):
    """Short timezone name like CEST, JST or UTC."""
    now = qotd_now(tz_name)
    label = now.strftime("%Z")
    if not label:
        label = now.strftime("%z")
    return label or "UTC"


def _easter_date(year):
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return datetime.date(year, month, day)


def holiday_key(day):
    """Return the holiday_questions.json key for a date."""
    if day.month == 11 and day.weekday() == 3 and 22 <= day.day <= 28:
        return "thanksgiving"
    if day == _easter_date(day.year):
        return "easter"
    return day.strftime("%m-%d")


def holiday_qotd(tz_name=None, day=None):
    """Return a themed question for the date, or None on a normal day."""
    if day is None:
        day = qotd_now(tz_name).date()
    key = holiday_key(day)
    try:
        with open("holiday_questions.json", encoding="utf-8") as f:
            holidays = json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.error("Failed to load holiday questions: %s", e)
        return None
    questions = holidays.get(key) if isinstance(holidays, dict) else None
    if not isinstance(questions, list) or not questions:
        return None
    return random.choice(questions)


def qotd_minutes(time_str=None):
    """Parse an HH:MM string into minutes of day, or None when invalid."""
    if not time_str:
        return None
    try:
        hours, minutes = time_str.split(":")
        hours, minutes = int(hours), int(minutes)
        if 0 <= hours <= 23 and 0 <= minutes <= 59:
            return hours * 60 + minutes
    except (ValueError, AttributeError):
        pass
    return None


def _admin_event_writer():
    while True:
        event = admin_event_queue.get()
        if event is None:
            break
        batch = [event]
        stopping = False
        while len(batch) < 50:
            try:
                item = admin_event_queue.get_nowait()
                if item is None:
                    stopping = True
                    break
                batch.append(item)
            except queue.Empty:
                break
        conn = None
        try:
            conn = get_db()
            for ev in batch:
                conn.execute(
                    "INSERT INTO admin_events (ts, event_type, detail, guild_id, user_id) VALUES (?, ?, ?, ?, ?)",
                    (int(time.time()), ev[0], ev[1], ev[2], ev[3])
                )
            conn.commit()
        except Exception as e:
            logger.error("admin event batch write failed (%d events): %s", len(batch), e)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if stopping:
            break


def log_admin_event(event_type, detail="", guild_id=None, user_id=None):
    admin_event_queue.put((event_type, detail, guild_id, user_id))


def start_admin_event_writer():
    import threading
    threading.Thread(target=_admin_event_writer, daemon=True).start()


def get_vote_boost(user_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        row = cur.execute(
            "SELECT multiplier FROM vote_boosts WHERE user_id=? AND expires_at > ?",
            (user_id, int(time.time()))
        ).fetchone()
        return row["multiplier"] if row else 1.0
    except sqlite3.OperationalError:
        return 1.0
    finally:
        conn.close()


LEVEL_TIERS = [
    (1, "✨", "Stardust", 0x95A5A6),
    (5, "☄️", "Nova", 0xE67E22),
    (10, "🪐", "Orbit", 0xF1C40F),
    (15, "🌠", "Comet", 0x00BCD4),
    (20, "🌀", "Pulsar", 0x9B59B6),
    (25, "🌫️", "Nebula", 0x3498DB),
    (30, "🌒", "Eclipse", 0x2ECC71),
    (40, "💫", "Supernova", 0xE74C3C),
    (50, "🔆", "Quasar", 0xF39C12),
    (60, "🕳️", "Singularity", 0xE84393),
    (80, "🌌", "Cosmic", 0x8E44AD),
    (100, "🌑", "Voidborne", 0x16A085),
]
LEVEL_RANK_UP_LEVELS = {tier[0] for tier in LEVEL_TIERS} - {1}


def build_level_up_embed(member, level, progress, out_of, boost=None, new_roles=None, ping=True):
    idx = 0
    for i, tier in enumerate(LEVEL_TIERS):
        if level >= tier[0]:
            idx = i
    icon, rank, color = LEVEL_TIERS[idx][1:]
    is_rank_up = level in LEVEL_RANK_UP_LEVELS
    percent = (progress / out_of) * 100 if out_of else 0
    filled_blocks = round(percent / 100 * 10)
    bar = f"{'▰' * filled_blocks}{'▱' * (10 - filled_blocks)}"

    user_text = member.mention if ping else str(member)
    embed = discord.Embed(
        title=f"{icon} {'Rank Up!' if is_rank_up else 'Level Up!'}",
        description=f"{user_text} reached **Level {level}** and {'ascended to' if is_rank_up else 'is now a'} **{rank}**!",
        color=color,
    )

    if idx + 1 < len(LEVEL_TIERS):
        next_min, next_icon, next_name, _ = LEVEL_TIERS[idx + 1]
        levels_left = next_min - level
        embed.description += f"\n{next_icon} **{levels_left}** level{'s' if levels_left != 1 else ''} until **{next_name}**!"

    embed.set_thumbnail(url=member.display_avatar.url)

    embed.add_field(
        name=f"Progress to Level {level + 1}",
        value=(
            f"[{bar}] `{progress:,} / {out_of:,} XP` • {percent:.1f}%\n"
            + (
                f"⚡ **{boost['multiplier']:.1f}x XP boost** active for **{int((boost['expires_at'] - time.time()) // 60)} min**!"
                if boost
                else f"⚡ Vote for **2x XP** for **4 hours**, doubling every message and voice minute! <{VOTE_PRIMARY_LINK}>"
            )
        ),
        inline=False,
    )

    if new_roles:
        roles = " ".join(role.mention for role in new_roles)
        embed.add_field(
            name="🏅 New Role" if len(new_roles) == 1 else "🏅 New Roles",
            value=f"You've earned the **{roles}** role{'s' if len(new_roles) > 1 else ''}!",
            inline=False,
        )

    embed.set_footer(text="VoidWave • Vote for 2x XP! /vote")
    embed.timestamp = datetime.datetime.now(datetime.timezone.utc)
    return embed


def format_seconds(seconds):
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds or not parts:
        parts.append(f"{seconds}s")

    return " ".join(parts)


def format_minutes(minutes):
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)

    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")

    return " ".join(parts)


def log_stats(bot):
    conn = get_db()
    cur = conn.cursor()

    total_guilds = len(bot.guilds)
    total_members = sum(g.member_count or 0 for g in bot.guilds)

    cur.execute("SELECT COUNT(*) FROM users")
    total_users = cur.fetchone()[0]

    cur.execute("SELECT COALESCE(SUM(total_xp), 0) FROM users")
    total_xp = cur.fetchone()[0]

    cur.execute("SELECT COALESCE(SUM(total_messages), 0) FROM users")
    total_messages = cur.fetchone()[0]

    cur.execute("SELECT COALESCE(SUM(total_messages_xp), 0) FROM users")
    total_messages_xp = cur.fetchone()[0]

    cur.execute("SELECT COALESCE(SUM(vc_minutes), 0) FROM users")
    total_vc_minutes = cur.fetchone()[0]

    cur.execute("SELECT COALESCE(SUM(vc_xp_minutes), 0) FROM users")
    total_vc_xp_minutes = cur.fetchone()[0]

    cur.execute("SELECT COALESCE(AVG(level), 0) FROM users")
    avg_level = round(cur.fetchone()[0], 2)

    cur.execute("SELECT COUNT(*) FROM user_ratings")
    total_ratings = cur.fetchone()[0]

    cur.execute("SELECT COALESCE(AVG(rating), 0) FROM user_ratings")
    avg_rating = round(cur.fetchone()[0], 1)

    rating_distribution = {rating: 0 for rating in range(1, 6)}
    for r in cur.execute("SELECT rating, COUNT(*) c FROM user_ratings GROUP BY rating"):
        if 1 <= r["rating"] <= 5:
            rating_distribution[r["rating"]] = r["c"]

    conn.close()

    snapshot = {
        "timestamp": datetime.datetime.now().isoformat(),
        "total_guilds": total_guilds,
        "total_members": total_members,
        "total_users": total_users,
        "total_xp": total_xp,
        "total_messages": total_messages,
        "total_messages_xp": total_messages_xp,
        "total_vc_minutes": total_vc_minutes,
        "total_vc_xp_minutes": total_vc_xp_minutes,
        "avg_level": avg_level,
        "total_ratings": total_ratings,
        "avg_rating": avg_rating,
        "rating_distribution": rating_distribution,
    }

    history = []
    if os.path.exists(STATS_LOG_FILE):
        try:
            with open(STATS_LOG_FILE, "r") as f:
                history = json.load(f)
        except (json.JSONDecodeError, IOError):
            history = []

    def _hour_key(ts):
        try:
            return datetime.datetime.fromisoformat(ts).strftime("%Y-%m-%dT%H")
        except (ValueError, TypeError):
            return None

    cur_hour = _hour_key(snapshot["timestamp"])
    if cur_hour and history and _hour_key(history[-1].get("timestamp", "")) == cur_hour:
        history[-1] = snapshot
    else:
        history.append(snapshot)

    with open(STATS_LOG_FILE, "w") as f:
        json.dump(history, f, indent=2)

    logger.info("Stats snapshot logged (%s guilds, %s members, %s XP)", total_guilds, total_members, total_xp)


AI_LANGUAGE_AUTO = "auto"
AI_LANGUAGE_ALIASES = {"auto": "Auto", "none": "Auto", "off": "Auto", "default": "Auto"}
AI_LANGUAGES = [
    "Afrikaans", "Albanian", "Amharic", "Arabic", "Armenian", "Azerbaijani",
    "Basque", "Belarusian", "Bengali", "Bosnian", "Bulgarian", "Burmese",
    "Catalan", "Cebuano", "Chinese (Simplified)", "Chinese (Traditional)", "Croatian", "Czech",
    "Danish", "Dutch",
    "English", "Esperanto", "Estonian",
    "Filipino", "Finnish", "French",
    "Galician", "Georgian", "German", "Greek", "Gujarati",
    "Haitian Creole", "Hausa", "Hawaiian", "Hebrew", "Hindi", "Hmong", "Hungarian",
    "Icelandic", "Igbo", "Indonesian", "Irish", "Italian",
    "Japanese", "Javanese",
    "Kannada", "Kazakh", "Khmer", "Kinyarwanda", "Korean", "Kurdish", "Kyrgyz",
    "Lao", "Latin", "Latvian", "Lithuanian", "Luxembourgish",
    "Macedonian", "Malagasy", "Malay", "Malayalam", "Maltese", "Maori", "Marathi", "Mongolian",
    "Nepali", "Norwegian",
    "Odia",
    "Pashto", "Persian", "Polish", "Portuguese", "Punjabi",
    "Romanian", "Russian",
    "Samoan", "Scots Gaelic", "Serbian", "Sesotho", "Shona", "Sindhi", "Sinhala", "Slovak", "Slovenian", "Somali", "Spanish", "Sundanese", "Swahili", "Swedish",
    "Tajik", "Tamil", "Tatar", "Telugu", "Thai", "Turkish", "Turkmen",
    "Ukrainian", "Urdu", "Uyghur", "Uzbek",
    "Vietnamese",
    "Welsh",
    "Xhosa",
    "Yiddish", "Yoruba",
    "Zulu",
]


def normalize_ai_language(value):
    if value is None:
        return None
    cleaned = str(value).replace("<|", "").replace("|>", "").strip()
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return None
    alias = AI_LANGUAGE_ALIASES.get(cleaned.lower())
    if alias:
        return alias
    return cleaned[:40]


def ai_language_instruction(value):
    language = normalize_ai_language(value)
    if not language or language == "Auto":
        return "Reply in the same language the user uses."
    return f"Reply in {language}."


async def get_llm_response(msg, display_name, user_id, reply_info=None):
    start = time.time()
    language = await asyncio.to_thread(get_user_pref, user_id, "ai_language")
    for attempt in range(5):
        reply, info = await asyncio.to_thread(ask_llm, msg, display_name, user_id, reply_info, language)

        if reply and reply.strip() and isinstance(reply, str):
            if user_id not in ai_tip_sent:
                ai_tip_sent.add(user_id)
                reply += "\n> Tip: use `/aitoggle` to turn AI replies off, or `/prefs ai-language` to set your AI language. Check `/aiinfo` for AI details and `/help` for commands."
            if time.time() - start >= SLOW_RESPONSE_THRESHOLD:
                reply += ("\n\n> This was a bit slow because the model was still starting up.\n"
                          "> This might be the first response, next ones should be much faster!")
            return reply, info + f", Attempts: {attempt + 1}"

        logger.warning("LLM empty response, retrying (%s/5)", attempt + 1)
        await asyncio.sleep(0.5)

    logger.error("LLM empty response after 5 tries")
    return "VoidWave couldn't generate a response. Please try again.", "Empty response after 5 tries"


async def level_autocomplete(interaction: Interaction, current: str):
    conn = get_db()
    try:
        cur = conn.cursor()

        guild_id = interaction.guild.id if interaction.guild else None

        rows = cur.execute("SELECT level FROM level_roles WHERE guild_id = ?", (guild_id,)).fetchall()

        levels = [str(r[0]) for r in rows]

        return [app_commands.Choice(name=level, value=level) for level in levels if current in level][:25]
    finally:
        conn.close()


def get_command_path(interaction):
    data = interaction.data

    parts = [data["name"]]
    options = data.get("options", [])

    while options:
        opt = options[0]

        if opt.get("type") in (1, 2):
            parts.append(opt["name"])
            options = opt.get("options", [])
        else:
            break

    return "/" + " ".join(parts)


def extract_options(options):
    if not options:
        return {}

    out = {}

    for opt in options:
        if "value" in opt:
            out[opt["name"]] = opt["value"]

        elif "options" in opt:
            out.update(extract_options(opt["options"]))

    return out


SECONDS_PER_DAY = 86400


def period_start_day(period):
    """Return the earliest UTC day (inclusive) for a period label, or None for all time."""
    windows = {"Daily": 1, "Weekly": 7, "Monthly": 30}
    days = windows.get(period)
    if not days:
        return None
    return int(time.time() // SECONDS_PER_DAY) - (days - 1)


def bump_daily_stats(cur, guild_id, user_id, now, messages=0, xp=0, vc_minutes=0):
    """Upsert today's per-user stats bucket (UTC day) backing the period leaderboards."""
    day = int(now // SECONDS_PER_DAY)
    cur.execute(
        """
        INSERT INTO user_stats_daily (guild_id, user_id, day, xp, messages, vc_minutes)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(guild_id, user_id, day) DO UPDATE SET
            xp = xp + excluded.xp,
            messages = messages + excluded.messages,
            vc_minutes = vc_minutes + excluded.vc_minutes
        """,
        (guild_id, user_id, day, xp, messages, vc_minutes),
    )


def prune_admin_events(days=30):
    """Drop admin activity events older than `days` days to cap table growth."""
    cutoff = int(time.time()) - days * 86400
    conn = get_db()
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'admin_events'"
        ).fetchone()
        if not exists:
            return
        conn.execute("DELETE FROM admin_events WHERE ts < ?", (cutoff,))
        conn.commit()
    except sqlite3.Error as e:
        logger.error("Failed to prune admin events: %s", e)
    finally:
        conn.close()


def prune_daily_stats(days=31):
    """Drop per-day stat buckets older than `days` days; they only back rolling periods."""
    cutoff = int(time.time() // SECONDS_PER_DAY) - days
    conn = get_db()
    try:
        conn.execute("DELETE FROM user_stats_daily WHERE day < ?", (cutoff,))
        conn.commit()
    except sqlite3.Error as e:
        logger.error("Failed to prune daily stats: %s", e)
    finally:
        conn.close()


def _do_message_xp(guild_id, user_id, display_name, username, avatar_key, content_len):
    conn = get_db()
    try:
        cur = conn.cursor()
        now = time.time()
        avatar = avatar_key
        last_ts = last_xp.get((guild_id, user_id))
        is_new = cur.execute(
            "SELECT 1 FROM users WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)
        ).fetchone() is None

        if cur.execute(
            "SELECT 1 FROM user_blocks WHERE user_id=? AND feature=? "
            "AND (expires_at IS NULL OR expires_at > ?)",
            (user_id, "leveling", int(now))
        ).fetchone():
            return None

        if content_len < 5 or (last_ts is not None and now - last_ts < XP_COOLDOWN):
            cur.execute("""
                INSERT INTO users (
                    guild_id, user_id, display_name, username,
                    level, progress, out_of,
                    last_message, total_messages, total_messages_xp, total_xp,
                    vc_minutes, vc_xp_minutes,
                    avatar_hash
                )
                VALUES (?, ?, ?, ?, 0, 0, 100, ?, 1, 0, 0, 0, 0, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    total_messages = total_messages + 1,
                    last_message = excluded.last_message,
                    display_name = excluded.display_name,
                    username = excluded.username,
                    avatar_hash = excluded.avatar_hash
            """, (guild_id, user_id, display_name, username, str(datetime.datetime.now()), avatar))
            bump_daily_stats(cur, guild_id, user_id, now, messages=1)
            conn.commit()
            if is_new:
                logger.info("New user row created: %s (ID: %s) in guild %s", display_name, user_id, guild_id)
            return None

        xp = random.randint(1, 15)
        boost_row = cur.execute(
            "SELECT multiplier FROM vote_boosts WHERE user_id=? AND expires_at > ?",
            (user_id, int(now))
        ).fetchone()
        multiplier = boost_row["multiplier"] if boost_row else 1.0
        if multiplier > 1:
            xp = int(xp * multiplier)
        last_xp[(guild_id, user_id)] = now

        row = cur.execute("""
            INSERT INTO users (
                guild_id, user_id, display_name, username,
                level, progress, out_of,
                last_message, total_messages, total_messages_xp, total_xp,
                vc_minutes, vc_xp_minutes,
                avatar_hash
            )
            VALUES (?, ?, ?, ?, 0, ?, 100, ?, 1, 1, ?, 0, 0, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                progress = progress + ?,
                total_xp = total_xp + ?,
                total_messages = total_messages + 1,
                total_messages_xp = total_messages_xp + 1,
                last_message = excluded.last_message,
                avatar_hash = excluded.avatar_hash,
                username = excluded.username,
                display_name = excluded.display_name
            RETURNING level, progress, out_of, total_xp
        """, (
            guild_id, user_id, display_name, username,
            xp, str(datetime.datetime.now()), xp, avatar,
            xp, xp,
        )).fetchone()

        payload = None
        if row:
            level = row["level"]
            progress = row["progress"]
            out_of = row["out_of"]

            if progress >= out_of:
                progress -= out_of
                level += 1
                out_of = int(100 + level * 20)
                level_channel = cur.execute(
                    "SELECT level_channel_id, level_channel_enabled, levelup_ping_enabled FROM guild_settings WHERE guild_id = ?",
                    (guild_id,)
                ).fetchone()
                level_channel = dict(level_channel) if level_channel else None
                boost = cur.execute(
                    "SELECT multiplier, expires_at FROM vote_boosts WHERE user_id=? AND expires_at > ?",
                    (user_id, int(time.time()))
                ).fetchone()
                level_roles = cur.execute(
                    "SELECT level, role_id FROM level_roles WHERE guild_id = ?",
                    (guild_id,)
                ).fetchall()
                new_role_ids = []
                if level_roles:
                    for req_level, role_id in level_roles:
                        if level >= req_level:
                            new_role_ids.append(role_id)

                cur.execute(
                    "UPDATE users SET level=?, progress=?, out_of=? WHERE guild_id=? AND user_id=?",
                    (level, progress, out_of, guild_id, user_id)
                )
                payload = {
                    "level": level,
                    "progress": progress,
                    "out_of": out_of,
                    "boost": dict(boost) if boost else None,
                    "new_role_ids": new_role_ids,
                    "level_channel_id": level_channel["level_channel_id"] if level_channel else None,
                    "level_channel_enabled": bool(level_channel and level_channel["level_channel_enabled"]),
                    "levelup_ping_enabled": bool(level_channel["levelup_ping_enabled"]) if level_channel and "levelup_ping_enabled" in level_channel and level_channel["levelup_ping_enabled"] is not None else True,
                }

        bump_daily_stats(cur, guild_id, user_id, now, messages=1, xp=xp)
        conn.commit()
        if is_new:
            logger.info("New user row created: %s (ID: %s) in guild %s", display_name, user_id, guild_id)
        return payload
    except sqlite3.Error as e:
        logger.error("Failed to add message XP for %s in %s: %s", user_id, guild_id, e)
        return None
    finally:
        conn.close()


async def add_message_xp(bot, message):
    if not message.guild:
        return
    guild_id = message.guild.id
    user_id = message.author.id
    avatar_key = message.author.avatar.key if message.author.avatar else None

    payload = await asyncio.to_thread(
        _do_message_xp,
        guild_id,
        user_id,
        message.author.display_name,
        message.author.name,
        avatar_key,
        len(message.content),
    )
    if not payload:
        return

    level = payload["level"]
    progress = payload["progress"]
    out_of = payload["out_of"]
    boost = payload["boost"]

    is_rank_up = level in LEVEL_RANK_UP_LEVELS
    if is_rank_up:
        tier = next(t for t in reversed(LEVEL_TIERS) if level >= t[0])
        logger.info("RANK UP: %s (ID: %s) ascended to %s at Level %s in guild %s", message.author, user_id, tier[2], level, guild_id)
    else:
        logger.info("Level up: %s (ID: %s) reached level %s in guild %s", message.author, user_id, level, guild_id)

    has_channel = bool(
        payload["level_channel_id"]
        and payload["level_channel_enabled"]
        and isinstance(bot.get_channel(payload["level_channel_id"]), discord.TextChannel)
    )
    if not has_channel:
        logger.warning("Level up for %s (ID: %s) in guild %s but no enabled level-up channel is set", message.author, user_id, guild_id)

    new_roles = []
    for role_id in payload["new_role_ids"]:
        role = message.guild.get_role(role_id)
        if role and role not in message.author.roles:
            try:
                await message.author.add_roles(role)
                new_roles.append(role)
                logger.info("Granted level-reward role %s (ID: %s) to %s in guild %s", role, role.id, message.author, guild_id)
            except discord.Forbidden:
                logger.warning("Missing permissions to assign role %s in guild %s", role_id, guild_id)
            except Exception as e:
                logger.error("Failed to assign role: %s", e)

    if has_channel:
        channel = bot.get_channel(payload["level_channel_id"])
        ping = payload.get("levelup_ping_enabled", True)
        embed = build_level_up_embed(
            member=message.author,
            level=level,
            progress=progress,
            out_of=out_of,
            boost=boost,
            new_roles=new_roles or None,
            ping=ping,
        )
        try:
            content = f"{message.author.mention} reached Level {level}!" if ping else f"Reached Level {level}!"
            await channel.send(content=content, embed=embed)
        except discord.Forbidden:
            logger.warning("Missing permissions to send level-up message in %s for guild %s", channel.id, guild_id)
        except Exception as e:
            logger.error("Failed to send level-up message: %s", e)


async def send_qotd(bot, channel_id, role_id, guild_id):
    channel = bot.get_channel(channel_id)

    if not channel or not isinstance(channel, discord.TextChannel):
        logger.warning("QOTD channel with ID %s not found for guild %s, disabling QOTD", channel_id, guild_id)
        try:
            conn = get_db()
            try:
                cur = conn.cursor()
                cur.execute("UPDATE guild_settings SET qotd_enabled=0 WHERE guild_id=?", (guild_id,))
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.error("Failed to disable QOTD for guild %s: %s", guild_id, e)
        return

    conn = get_db()
    cur = conn.cursor()

    queue = []

    try:
        guild_settings = cur.execute("SELECT last_qotd_id, last_qotd_thread_id, qotd_queue, delete_old_qotd, qotd_tz FROM guild_settings WHERE guild_id = ?", (guild_id,)).fetchone()

        if guild_settings and guild_settings["last_qotd_id"] and guild_settings["last_qotd_thread_id"] and guild_settings["delete_old_qotd"]:
            try:
                thread = channel.get_thread(guild_settings["last_qotd_thread_id"])
                if thread:
                    await thread.delete() # type: ignore
            except discord.Forbidden:
                logger.warning("Missing permissions to delete old QOTD thread for guild %s", guild_id)
            except Exception as e:
                logger.error("Failed to delete old QOTD thread: %s", e)

            try:
                old_msg = await channel.fetch_message(guild_settings["last_qotd_id"])
                await old_msg.delete()

            except discord.Forbidden:
                logger.warning("Missing permissions to delete old QOTD message for guild %s", guild_id)
            except Exception as e:
                logger.error("Failed to delete old QOTD message: %s", e)

        if guild_settings and guild_settings["qotd_queue"]:
            queue = json.loads(guild_settings["qotd_queue"])

    except Exception as e:
        logger.error("Failed to clean up old QOTD: %s", e)

    holiday_question = None
    try:
        holiday_question = holiday_qotd(guild_settings["qotd_tz"] if guild_settings else None)
    except Exception as e:
        logger.error("Failed to load holiday QOTD for guild %s: %s", guild_id, e)

    if holiday_question:
        question = holiday_question
    else:
        with open("questions.json", "r") as f:
            questions = json.load(f)

        if not queue:
            queue = list(range(len(questions)))
            random.shuffle(queue)

        question_index = queue.pop(0)
        question = questions[question_index]

    embed = discord.Embed(
        title="🧠 Question of the Day",
        description=(
            f"**{question}**\n\n"
            "> reply in the thread below 👀"
        ),
        color=0x7128fc,
        timestamp=datetime.datetime.now(datetime.timezone.utc)
    )
    embed.set_footer(text="New question every day • Powered by VoidWave • Vote for 2x XP! /vote")

    msg = None
    try:
        msg = await channel.send(embed=embed)
    except discord.Forbidden:
        logger.error("Missing permissions to send QOTD in channel %s for guild %s", channel_id, guild_id)
        conn.close()
        return
    except Exception as e:
        logger.error("Failed to send QOTD message: %s", e)
        conn.close()
        return

    thread = None
    try:
        thread = await msg.create_thread(name=f"💬 QOTD • {datetime.datetime.now().strftime('%b %d')}", auto_archive_duration=1440)
    except discord.Forbidden:
        logger.warning("Missing permissions to create thread in channel %s for guild %s", channel_id, guild_id)
    except Exception as e:
        logger.error("Failed to create QOTD thread: %s", e)

    role = channel.guild.get_role(role_id)
    if role and role.is_default():
        role_text = "@everyone"
    elif role:
        role_text = role.mention
    else:
        role_text = "everyone"

    if thread:
        try:
            await thread.send(
                f"Hey {role_text}! ✨\n\n"
                f"Today's question:\n"
                f"> **{question}**\n\n"
                f"What's your answer? Feel free to share your thoughts, stories, or hot takes!"
            )
        except discord.Forbidden:
            logger.warning("Missing permissions to send QOTD ping in thread for guild %s", guild_id)
        except Exception as e:
            logger.error("Failed to send QOTD ping: %s", e)

    try:
        cur.execute("UPDATE guild_settings SET last_qotd_id=?, last_qotd_thread_id=?, qotd_queue=? WHERE guild_id=?", (msg.id, thread.id if thread else None, json.dumps(queue), guild_id))
        conn.commit()

    except Exception as e:
        logger.error("Failed to save QOTD info to database: %s", e)

    finally:
        conn.close()


class LLMRequest:
    def __init__(self, prompt, ctx, reply_info=None):
        self.prompt = prompt
        self.reply_info = reply_info
        self.ctx = ctx


async def llm_worker(bot):
    while True:
        req = await llm_queue.get()
        prompt = req.prompt
        reply_info = req.reply_info
        ctx = req.ctx

        reply = ""
        info = ""

        try:
            async with ctx.channel.typing():
                reply, info = await get_llm_response(prompt, ctx.author.name, ctx.author.id, reply_info)

                if ctx.content.endswith("--stats"):
                    reply += f"\n> {info}"

        except Exception as e:
            reply = f"VoidWave couldn't generate a response. Please try again later.\n> {e}"

        finally:
            try:
                await ctx.reply(reply, allowed_mentions=discord.AllowedMentions.none())
            except discord.errors.HTTPException:
                pass
            if os.getenv("DEBUG") == "true":
                logger.info("LLM response to %s (ID: %s): %s (%s)", ctx.author, ctx.author.id, reply, info)
            await asyncio.sleep(1)
            llm_queue_size.pop(0)
            llm_queue.task_done()
