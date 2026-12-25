import time

from flask import redirect, render_template, request, url_for

from . import admin_bp
from .constants import BLOCK_FEATURES
from .helpers import _db, _ensure_admin_tables

DISCORD_EPOCH_MS = 1420070400000


def _snowflake_ts(user_id):
    try:
        ms = (int(user_id) >> 22) + DISCORD_EPOCH_MS
        return ms / 1000
    except Exception:
        return None


def _account_age_days(user_id, now=None):
    ts = _snowflake_ts(user_id)
    if not ts:
        return None
    now = time.time() if now is None else now
    return max(0, int((now - ts) / 86400))


def _fmt_age(days):
    if days is None:
        return "unknown"
    if days < 30:
        return f"{days}d"
    months = days // 30
    if months < 24:
        return f"{months}mo"
    years = days // 365
    rem_m = (days % 365) // 30
    return f"{years}y {rem_m}mo" if rem_m else f"{years}y"


def _severity(score):
    if score >= 80:
        return "critical"
    if score >= 50:
        return "high"
    if score >= 25:
        return "medium"
    return "low"


def _add_flag(flags, score, label, detail, kind):
    flags.append({"score": score, "label": label, "detail": detail, "kind": kind})


def _collect_user_flags(row, now, msg_day_map=None):
    flags = []
    vc = int(row["vc_minutes"] or 0)
    msg = int(row["total_messages"] or 0)
    msg_xp = int(row["total_messages_xp"] or 0)
    xp = int(row["total_xp"] or 0)
    level = int(row["level"] or 0)
    age_days = _account_age_days(row["user_id"], now)
    vc_hours = vc / 60

    d1_xp = int(row.get("xp_1d") or 0)
    d7_xp = int(row.get("xp_7d") or 0)
    d1_msg = int(row.get("msg_1d") or 0)
    d7_msg = int(row.get("msg_7d") or 0)
    d7_vc = int(row.get("vc_7d") or 0)
    d1_vc = int(row.get("vc_1d") or 0)

    # VC-heavy / low-message alt farming (supporting signal, not decisive on its own)
    if vc >= 1440 and msg <= 10:
        ratio = vc / max(msg, 1)
        _add_flag(flags, 20, "Huge VC with almost no messages",
                  f"{vc_hours:.1f}h VC but only {msg} messages ({ratio:.0f} VC min/msg). Can indicate idle/alt farming.", "vc")
    elif vc >= 600 and msg <= 20:
        ratio = vc / max(msg, 1)
        _add_flag(flags, 12, "VC heavy, very few messages",
                  f"{vc_hours:.1f}h VC but only {msg} messages ({ratio:.0f} VC min/msg).", "vc")
    elif vc >= 3000 and msg <= 100:
        _add_flag(flags, 8, "High VC with low message activity",
                  f"{vc_hours:.1f}h VC, {msg} messages, {msg_xp} XP-earning messages.", "vc")

    # Unrealistic daily / weekly XP
    if d1_xp >= 12000:
        _add_flag(flags, 45, "Extreme XP gain (24h)",
                  f"{d1_xp:,} XP in last 24h ({d1_msg:,} msgs, {d1_vc/60:.1f}h VC).", "xp")
    elif d1_xp >= 7000:
        _add_flag(flags, 25, "Very high XP gain (24h)",
                  f"{d1_xp:,} XP in last 24h ({d1_msg:,} msgs, {d1_vc/60:.1f}h VC).", "xp")

    if d7_xp >= 50000:
        _add_flag(flags, 35, "Extreme XP gain (7d)",
                  f"{d7_xp:,} XP in last 7 days ({d7_msg:,} msgs, {d7_vc/60:.1f}h VC).", "xp")
    elif d7_xp >= 25000:
        _add_flag(flags, 18, "Very high XP gain (7d)",
                  f"{d7_xp:,} XP in last 7 days ({d7_msg:,} msgs, {d7_vc/60:.1f}h VC).", "xp")

    # Message volume / botting-like pace
    if d1_msg >= 1500:
        _add_flag(flags, 40, "Extreme message volume (24h)",
                  f"{d1_msg:,} messages in last 24h (avg {d1_msg/24:.1f}/hr).", "messages")
    elif d1_msg >= 800:
        _add_flag(flags, 20, "Very high message volume (24h)",
                  f"{d1_msg:,} messages in last 24h (avg {d1_msg/24:.1f}/hr).", "messages")

    if d7_msg >= 7000:
        _add_flag(flags, 25, "Sustained high message volume (7d)",
                  f"{d7_msg:,} messages in last 7 days (avg {d7_msg/7:.0f}/day).", "messages")

    # Suspiciously perfect XP/message ratio at high volume
    if msg >= 500 and msg_xp > 0:
        earned_ratio = msg_xp / max(msg, 1)
        if earned_ratio > 0.98 and d7_msg >= 2000:
            _add_flag(flags, 15, "Near-perfect XP message ratio",
                      f"{msg_xp:,}/{msg:,} messages earned XP ({earned_ratio*100:.1f}%) with high volume.", "messages")

    # Repetitive daily message pattern (bot/script signal)
    if msg_day_map:
        vals = [int(v) for v in msg_day_map.values() if int(v) > 0]
        if len(vals) >= 5:
            most = max(set(vals), key=vals.count)
            same = sum(1 for v in vals if v == most)
            avg = sum(vals) / len(vals)
            spread = (max(vals) - min(vals)) / max(avg, 1)
            if same >= 5 and most >= 20 and (same / len(vals)) >= 0.7:
                _add_flag(flags, 45, "Identical message count across many days",
                          f"Sent exactly {most} messages on {same}/{len(vals)} active days (last 30d).", "messages")
            elif len(vals) >= 7 and spread <= 0.05 and avg >= 30:
                _add_flag(flags, 35, "Unnaturally consistent daily messages",
                          f"Messages/day stayed within {(spread*100):.1f}% spread over {len(vals)} active days (avg {avg:.1f}/day).", "messages")

    # New/alt account signals (Discord snowflake age)
    if age_days is not None:
        if age_days < 30 and (xp >= 5000 or vc >= 600 or level >= 10):
            _add_flag(flags, 30, "Very new account with high activity",
                      f"Account ~{_fmt_age(age_days)} old but level {level}, {xp:,} XP, {vc_hours:.1f}h VC.", "alt")
        elif age_days < 90 and (xp >= 20000 or vc >= 3000):
            _add_flag(flags, 18, "New account with unusually high activity",
                      f"Account ~{_fmt_age(age_days)} old but level {level}, {xp:,} XP, {vc_hours:.1f}h VC.", "alt")

    # Near-constant VC presence (strongest signal)
    if d7_vc >= 20 * 60 * 7:
        _add_flag(flags, 75, "Near-constant VC presence (7d)",
                  f"{d7_vc/60:.1f}h in VC over last 7 days ({d7_vc/7/60:.1f}h/day avg). Extremely sustained presence.", "vc")
    elif d7_vc >= 16 * 60 * 7:
        _add_flag(flags, 45, "Very high VC presence (7d)",
                  f"{d7_vc/60:.1f}h in VC over last 7 days ({d7_vc/7/60:.1f}h/day avg).", "vc")
    if d1_vc >= 22 * 60:
        _add_flag(flags, 55, "Near-constant VC presence (24h)",
                  f"{d1_vc/60:.1f}h in VC in last 24h.", "vc")
    elif d1_vc >= 16 * 60:
        _add_flag(flags, 25, "Very high VC presence (24h)",
                  f"{d1_vc/60:.1f}h in VC in last 24h.", "vc")

    score = min(100, sum(f["score"] for f in flags))
    return flags, score, age_days


def _day_pattern_similarity(days_a, days_b):
    # days_*: dict day -> vc_minutes
    common = [d for d in days_a.keys() if d in days_b]
    if len(common) < 3:
        return 0.0, 0
    close = 0
    for d in common:
        a = days_a[d]
        b = days_b[d]
        diff = abs(a - b)
        mx = max(a, b, 1)
        if diff <= 15 or diff / mx <= 0.05:
            close += 1
    return close / len(common), len(common)


@admin_bp.route("/antifarm/hide", methods=["POST"])
def antifarm_hide():
    guild_id = (request.form.get("guild_id") or "").strip()
    user_id = (request.form.get("user_id") or "").strip()
    view = (request.form.get("view") or "high").strip()
    selected_guild = (request.form.get("selected_guild") or "").strip()
    if guild_id.isdigit() and user_id.isdigit():
        _ensure_admin_tables()
        conn = _db()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO antifarm_hidden (guild_id, user_id, hidden_at) VALUES (?, ?, ?)",
                (int(guild_id), int(user_id), int(time.time())),
            )
            conn.commit()
        finally:
            conn.close()
    return redirect(url_for("admin.antifarm", guild_id=selected_guild or None, view=view))


@admin_bp.route("/antifarm/unhide", methods=["POST"])
def antifarm_unhide():
    guild_id = (request.form.get("guild_id") or "").strip()
    user_id = (request.form.get("user_id") or "").strip()
    view = (request.form.get("view") or "high").strip()
    selected_guild = (request.form.get("selected_guild") or "").strip()
    if guild_id.isdigit() and user_id.isdigit():
        _ensure_admin_tables()
        conn = _db()
        try:
            conn.execute("DELETE FROM antifarm_hidden WHERE guild_id=? AND user_id=?", (int(guild_id), int(user_id)))
            conn.commit()
        finally:
            conn.close()
    return redirect(url_for("admin.antifarm", guild_id=selected_guild or None, view=view))


_ANTIFARM_CACHE = {"ts": 0.0, "key": None, "data": None}


def compute_antifarm(guild_id=None, view="high", min_score_override=None, limit=200, include_hidden_rows=False):
    now = time.time()
    day_now = int(now // 86400)
    d1 = day_now
    d7 = day_now - 6
    d30 = day_now - 29
    min_score = 60 if view == "high" else 25
    if min_score_override is not None:
        min_score = max(0, min(100, int(min_score_override)))
    limit = max(10, min(500, int(limit)))

    conn = _db()
    try:
        guilds = conn.execute("""
            SELECT guild_id, COUNT(*) as users
            FROM users GROUP BY guild_id ORDER BY users DESC
        """).fetchall()

        where = "WHERE u.guild_id = ?" if guild_id else ""
        params = [guild_id] if guild_id else []

        rows = conn.execute(f"""
            SELECT
                u.guild_id, u.user_id, u.display_name, u.username, u.avatar_hash,
                u.level, u.total_xp, u.total_messages, u.total_messages_xp,
                u.vc_minutes, u.vc_xp_minutes, u.last_message,
                COALESCE(SUM(CASE WHEN d.day >= ? THEN d.xp ELSE 0 END), 0) AS xp_30d,
                COALESCE(SUM(CASE WHEN d.day >= ? THEN d.xp ELSE 0 END), 0) AS xp_7d,
                COALESCE(SUM(CASE WHEN d.day >= ? THEN d.xp ELSE 0 END), 0) AS xp_1d,
                COALESCE(SUM(CASE WHEN d.day >= ? THEN d.messages ELSE 0 END), 0) AS msg_30d,
                COALESCE(SUM(CASE WHEN d.day >= ? THEN d.messages ELSE 0 END), 0) AS msg_7d,
                COALESCE(SUM(CASE WHEN d.day >= ? THEN d.messages ELSE 0 END), 0) AS msg_1d,
                COALESCE(SUM(CASE WHEN d.day >= ? THEN d.vc_minutes ELSE 0 END), 0) AS vc_30d,
                COALESCE(SUM(CASE WHEN d.day >= ? THEN d.vc_minutes ELSE 0 END), 0) AS vc_7d,
                COALESCE(SUM(CASE WHEN d.day >= ? THEN d.vc_minutes ELSE 0 END), 0) AS vc_1d
            FROM users u
            LEFT JOIN user_stats_daily d
                ON d.guild_id = u.guild_id AND d.user_id = u.user_id AND d.day >= ?
            {where}
            GROUP BY u.guild_id, u.user_id
        """, [d30, d7, d1, d30, d7, d1, d30, d7, d1, d30] + params).fetchall()

        block_rows = conn.execute("SELECT user_id, feature, expires_at FROM user_blocks").fetchall()
        blocks_by_user = {}
        for b in block_rows:
            if b["expires_at"] is None or b["expires_at"] > now:
                blocks_by_user.setdefault(b["user_id"], []).append(b["feature"])

        try:
            hidden_rows = conn.execute("SELECT guild_id, user_id FROM antifarm_hidden").fetchall()
        except Exception:
            hidden_rows = []
        hidden = {(r["guild_id"], r["user_id"]) for r in hidden_rows}

        # precompute per-day activity for pattern checks
        _ensure_admin_tables()
        day_rows = conn.execute(f"""
            SELECT d.guild_id, d.user_id, d.day, d.vc_minutes, d.messages, d.xp
            FROM user_stats_daily d
            JOIN users u ON u.guild_id = d.guild_id AND u.user_id = d.user_id
            WHERE d.day >= ?
            {('AND d.guild_id = ?' if guild_id else '')}
        """, [d30] + params).fetchall()
        vc_days = {}
        msg_days = {}
        for r in day_rows:
            key = (r["guild_id"], r["user_id"])
            day = int(r["day"])
            vc = int(r["vc_minutes"] or 0)
            msgs = int(r["messages"] or 0)
            if vc > 0:
                vc_days.setdefault(key, {})[day] = vc
            if msgs > 0:
                msg_days.setdefault(key, {})[day] = msgs

        # build base user map
        users = {}
        for r in rows:
            row = dict(r)
            key = (row["guild_id"], row["user_id"])
            if key in hidden:
                continue
            row["blocks"] = blocks_by_user.get(row["user_id"], [])
            row["hidden"] = False
            flags, score, age_days = _collect_user_flags(row, now, msg_days.get(key, {}))
            # Don't punish already-handled VC cases
            if any(b in ("vc", "leveling") for b in row["blocks"]):
                flags = [f for f in flags if f["kind"] not in ("vc", "pair")]
                score = min(100, sum(f["score"] for f in flags))
            row["flags"] = flags
            row["score"] = score
            row["account_age_days"] = age_days
            row["account_age"] = _fmt_age(age_days)
            row["account_created"] = _snowflake_ts(row["user_id"])
            row["vc_hours"] = round((row["vc_minutes"] or 0) / 60, 1)
            row["pair_links"] = []
            users[key] = row

        # VC mirror pair detection (same guild)
        min_pair_vc = 360
        if guild_id:
            pair_rows = conn.execute("""
                SELECT guild_id, user_id, display_name, username, avatar_hash,
                       vc_minutes, total_messages, level, total_xp
                FROM users
                WHERE guild_id = ? AND vc_minutes >= ?
            """, (guild_id, min_pair_vc)).fetchall()
        else:
            pair_rows = conn.execute("""
                SELECT guild_id, user_id, display_name, username, avatar_hash,
                       vc_minutes, total_messages, level, total_xp
                FROM users
                WHERE vc_minutes >= ?
            """, (min_pair_vc,)).fetchall()

        by_guild = {}
        for r in pair_rows:
            d = dict(r)
            if (d["guild_id"], d["user_id"]) in hidden:
                continue
            by_guild.setdefault(r["guild_id"], []).append(d)

        pairs = []
        seen_pairs = set()
        for gid, members in by_guild.items():
            members.sort(key=lambda m: -(m["vc_minutes"] or 0))
            n = min(len(members), 400)
            for i in range(n):
                a = members[i]
                for j in range(i + 1, n):
                    b = members[j]
                    av = int(a["vc_minutes"] or 0)
                    bv = int(b["vc_minutes"] or 0)
                    maxv = max(av, bv)
                    if maxv < min_pair_vc:
                        continue
                    diff = abs(av - bv)
                    # Exact/same-minute mirror is the core signal (works even when one account is "main").
                    is_exact = diff == 0 and maxv >= 60
                    is_near_exact = diff <= 2 and maxv >= 360
                    is_tight_mirror = is_exact or is_near_exact or (diff <= 5 and maxv >= 720)
                    is_close_mirror = diff <= 15 and maxv >= 1440 and (diff / maxv) <= 0.01
                    is_mirror = is_tight_mirror or is_close_mirror
                    sim, common_days = _day_pattern_similarity(vc_days.get((gid, a["user_id"]), {}), vc_days.get((gid, b["user_id"]), {}))
                    pattern_match = sim >= 0.90 and common_days >= 5
                    pattern_support = pattern_match and (diff <= 30 or (diff / maxv) <= 0.02)
                    if not is_mirror and not pattern_support:
                        continue

                    key = tuple(sorted((a["user_id"], b["user_id"]))) + (gid,)
                    if key in seen_pairs:
                        continue
                    seen_pairs.add(key)

                    a_age = _account_age_days(a["user_id"], now)
                    b_age = _account_age_days(b["user_id"], now)
                    a_msgs = int(a["total_messages"] or 0)
                    b_msgs = int(b["total_messages"] or 0)
                    a_low = a_msgs <= 25 and av >= 720
                    b_low = b_msgs <= 25 and bv >= 720
                    a_very_low = a_msgs <= 10 and av >= 1440
                    b_very_low = b_msgs <= 10 and bv >= 1440
                    a_young = a_age is not None and a_age < 120
                    b_young = b_age is not None and b_age < 120

                    pair_score = 0
                    reasons = []
                    if diff == 0:
                        pair_score += 60
                        reasons.append(f"Identical VC totals: {av/60:.1f}h each (same-minute mirror).")
                    elif is_near_exact:
                        pair_score += 52
                        reasons.append(f"Near-identical VC totals: {av/60:.1f}h vs {bv/60:.1f}h (diff {diff}m).")
                    elif is_tight_mirror:
                        pair_score += 40
                        reasons.append(f"Very close VC totals: {av/60:.1f}h vs {bv/60:.1f}h (diff {diff}m).")
                    elif is_close_mirror:
                        pair_score += 28
                        reasons.append(f"Close VC totals: {av/60:.1f}h vs {bv/60:.1f}h (diff {diff}m, {(diff/maxv)*100:.2f}%).")
                    elif pattern_support:
                        pair_score += 20
                        reasons.append(f"Similar VC totals: {av/60:.1f}h vs {bv/60:.1f}h (diff {diff}m).")

                    if pattern_match:
                        pair_score += 14
                        reasons.append(f"Matching daily VC pattern on {common_days} common active days ({sim*100:.0f}% similar).")

                    if maxv >= 1440:
                        pair_score += 8
                        reasons.append("High total VC time (>= 24h).")
                    if maxv >= 10080:
                        pair_score += 8
                        reasons.append("Very high total VC time (>= 7 days).")

                    if a_very_low:
                        pair_score += 18
                        reasons.append(f"{a['display_name'] or a['user_id']} has almost no messages ({a_msgs}) despite {av/60:.1f}h VC.")
                    elif a_low:
                        pair_score += 10
                        reasons.append(f"{a['display_name'] or a['user_id']} has very few messages ({a_msgs}) despite {av/60:.1f}h VC.")
                    if b_very_low:
                        pair_score += 18
                        reasons.append(f"{b['display_name'] or b['user_id']} has almost no messages ({b_msgs}) despite {bv/60:.1f}h VC.")
                    elif b_low:
                        pair_score += 10
                        reasons.append(f"{b['display_name'] or b['user_id']} has very few messages ({b_msgs}) despite {bv/60:.1f}h VC.")

                    if a_young:
                        pair_score += 8
                        reasons.append(f"{a['display_name'] or a['user_id']} account is young ({_fmt_age(a_age)}).")
                    if b_young:
                        pair_score += 8
                        reasons.append(f"{b['display_name'] or b['user_id']} account is young ({_fmt_age(b_age)}).")

                    # Strong alt-farm combo: mirrored + one side looks like shell account
                    if is_mirror and (a_very_low or b_very_low):
                        pair_score += 12
                        reasons.append("Strong alt-farm combo: mirrored VC + shell-like low-message account.")
                    elif is_mirror and (a_low or b_low):
                        pair_score += 6

                    pair_score = min(100, pair_score)

                    msg_imbalance = (a_low and b_msgs >= 80) or (b_low and a_msgs >= 80)
                    a_row = users.get((gid, a["user_id"]), {})
                    b_row = users.get((gid, b["user_id"]), {})
                    a_presence = int(a_row.get("d7_vc", 0)) >= 16 * 60 * 7 or int(a_row.get("d1_vc", 0)) >= 20 * 60
                    b_presence = int(b_row.get("d7_vc", 0)) >= 16 * 60 * 7 or int(b_row.get("d1_vc", 0)) >= 20 * 60
                    has_presence = a_presence or b_presence
                    has_shell = a_low or b_low
                    has_young = a_young or b_young
                    obvious_shell = a_very_low or b_very_low
                    # Friends can share VC time. High-confidence pair needs a farming indicator:
                    # exact mirror + shell/imbalance/young/constant-presence, or constant presence on one side.
                    strong = (
                        (is_exact and (obvious_shell or msg_imbalance or has_young or has_presence or maxv >= 2880))
                        or (is_near_exact and (obvious_shell or msg_imbalance or (has_young and has_shell) or has_presence))
                        or (is_tight_mirror and has_presence and (obvious_shell or msg_imbalance or has_young))
                        or (pattern_support and has_presence and (obvious_shell or msg_imbalance))
                    )
                    # Medium: only for "all" view.
                    medium = (is_exact or is_near_exact) or (is_tight_mirror and (has_shell or has_young or has_presence))
                    if view == "high":
                        if not strong:
                            continue
                    else:
                        if not (strong or medium):
                            continue

                    pair = {
                        "guild_id": gid,
                        "a": a, "b": b,
                        "a_age": _fmt_age(a_age), "b_age": _fmt_age(b_age),
                        "a_blocks": blocks_by_user.get(a["user_id"], []),
                        "b_blocks": blocks_by_user.get(b["user_id"], []),
                        "diff": diff,
                        "sim": round(sim * 100),
                        "common_days": common_days,
                        "score": pair_score,
                        "severity": _severity(pair_score),
                        "reasons": reasons,
                    }
                    pairs.append(pair)

                    # Link pair evidence onto both users so the "main" account is not hidden.
                    for who, other, who_low, who_young in ((a, b, a_low, a_young), (b, a, b_low, b_young)):
                        u = users.get((gid, who["user_id"]))
                        if not u:
                            continue
                        other_name = other["display_name"] or other["username"] or str(other["user_id"])
                        who_msgs = int(who.get("total_messages") or 0)
                        other_msgs = int(other.get("total_messages") or 0)
                        detail = (
                            f"Linked with {other_name} ({other['user_id']}) in same guild: "
                            f"{av/60:.1f}h vs {bv/60:.1f}h VC (diff {diff}m), messages {who_msgs} vs {other_msgs}."
                        )
                        if pattern_match:
                            detail += f" Daily VC pattern {sim*100:.0f}% similar over {common_days} days."
                        bump = 35
                        if diff == 0:
                            bump += 25
                        elif is_near_exact:
                            bump += 18
                        elif is_tight_mirror:
                            bump += 10
                        elif is_close_mirror:
                            bump += 5
                        if who_low or who_young:
                            bump += 5
                        if a_very_low or b_very_low:
                            bump += 6
                        if pattern_match:
                            bump += 4
                        bump = min(70, bump)
                        existing = [f for f in u["flags"] if f["kind"] == "pair" and str(other["user_id"]) in f["detail"]]
                        if not existing:
                            u["flags"].append({"score": bump, "label": "Mirrored VC with another account", "detail": detail, "kind": "pair"})
                            u["score"] = min(100, u["score"] + bump)
                        u["pair_links"].append({
                            "other_id": other["user_id"],
                            "other_name": other_name,
                            "other_vc_hours": round((other["vc_minutes"] or 0) / 60, 1),
                            "other_messages": other_msgs,
                            "diff": diff,
                            "pair_score": pair_score,
                        })

        pairs.sort(key=lambda p: (-p["score"], -max(p["a"]["vc_minutes"] or 0, p["b"]["vc_minutes"] or 0)))
        pairs = pairs[:80]
        pair_user_keys = {(p["guild_id"], p["a"]["user_id"]) for p in pairs} | {(p["guild_id"], p["b"]["user_id"]) for p in pairs}

        try:
            hidden_count = conn.execute("SELECT COUNT(*) FROM antifarm_hidden" + (" WHERE guild_id=?" if guild_id else ""), params).fetchone()[0]
        except Exception:
            hidden_count = 0

        # finalize flagged users
        flagged = []
        for row in users.values():
            row["flags"] = sorted(row["flags"], key=lambda f: -f["score"])
            row["score"] = min(100, sum(f["score"] for f in row["flags"]))
            row["severity"] = _severity(row["score"])
            has_pair = any(f["kind"] == "pair" for f in row["flags"])
            # In high-confidence mode, require strong evidence.
            if view == "high":
                if has_pair:
                    if (row["guild_id"], row["user_id"]) not in pair_user_keys:
                        row["flags"] = [f for f in row["flags"] if f["kind"] != "pair"]
                        row["pair_links"] = []
                        row["score"] = min(100, sum(f["score"] for f in row["flags"]))
                        has_pair = False
                if not has_pair:
                    strong_presence = any(
                        f["label"] in ("Near-constant VC presence (7d)", "Near-constant VC presence (24h)", "Very high VC presence (7d)")
                        for f in row["flags"]
                    )
                    extreme_msg = any(f["score"] >= 35 and f["kind"] == "messages" for f in row["flags"])
                    extreme_xp = any(f["score"] >= 40 and f["kind"] == "xp" for f in row["flags"])
                    if not (strong_presence or extreme_msg or extreme_xp or row["score"] >= 80):
                        continue
            else:
                if row["score"] < min_score:
                    continue
            flagged.append(row)

        flagged.sort(key=lambda x: (-int(any("Near-constant VC presence" in f["label"] or "Very high VC presence (7d)" in f["label"] for f in x["flags"])), -int(any(f["kind"] == "pair" for f in x["flags"])), -x["score"], -(x["vc_minutes"] or 0), -(x["total_xp"] or 0)))
        total_flagged = len(flagged)
        flagged = flagged[:limit]

        try:
            hidden_rows_out = conn.execute("""
                SELECT h.guild_id, h.user_id, h.hidden_at, u.display_name, u.username
                FROM antifarm_hidden h
                LEFT JOIN users u ON u.guild_id = h.guild_id AND u.user_id = h.user_id
                """ + (" WHERE h.guild_id=?" if guild_id else "") + " ORDER BY h.hidden_at DESC LIMIT 200", params).fetchall()
        except Exception:
            hidden_rows_out = []

        summary = {
            "flagged": total_flagged,
            "shown": len(flagged),
            "critical": sum(1 for f in flagged if f["severity"] == "critical"),
            "high": sum(1 for f in flagged if f["severity"] == "high"),
            "pairs": len(pairs),
            "scanned": len(rows),
            "hidden": hidden_count,
        }
    finally:
        conn.close()

    return {
        "flagged": flagged,
        "pairs": pairs,
        "hidden_rows": [dict(r) for r in hidden_rows_out] if include_hidden_rows else [],
        "guilds": [dict(g) for g in guilds],
        "summary": summary,
        "min_score": min_score,
    }


def get_antifarm_summary(view="high"):
    now = time.time()
    key = (view,)
    cached = _ANTIFARM_CACHE
    if cached["data"] is not None and cached["key"] == key and now - cached["ts"] < 60:
        return cached["data"]
    try:
        data = compute_antifarm(view=view, limit=1, include_hidden_rows=False)
        summary = data["summary"]
    except Exception:
        summary = {"flagged": 0, "pairs": 0, "critical": 0, "high": 0, "hidden": 0, "scanned": 0}
    _ANTIFARM_CACHE.update({"ts": now, "key": key, "data": summary})
    return summary


@admin_bp.route("/antifarm")
def antifarm():
    guild_id_raw = (request.args.get("guild_id") or "").strip()
    guild_id = int(guild_id_raw) if guild_id_raw.isdigit() else None
    view = (request.args.get("view") or "high").strip().lower()
    if view not in ("high", "all"):
        view = "high"
    min_score_override = request.args.get("min_score")
    min_score_override = int(min_score_override) if (min_score_override and min_score_override.lstrip("-").isdigit()) else None
    limit = request.args.get("limit", default=200, type=int)

    data = compute_antifarm(guild_id=guild_id, view=view, min_score_override=min_score_override, limit=limit, include_hidden_rows=True)

    return render_template(
        "admin_antifarm.html",
        flagged=data["flagged"],
        pairs=data["pairs"],
        hidden_rows=data["hidden_rows"],
        guilds=data["guilds"],
        selected_guild=guild_id,
        view=view,
        min_score=data["min_score"],
        limit=max(10, min(500, int(limit))),
        summary=data["summary"],
        features=BLOCK_FEATURES,
    )
