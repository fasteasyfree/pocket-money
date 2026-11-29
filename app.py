#!/usr/bin/env python3
# pocket_money_v11.py - a small household pocket-money tracker (v11).
# Kids record chores; grown-ups approve or reject them.
# Changes vs v10:
#   - edit chores (name + value), kids (name + modifier) and grown-ups (name)
#     via new /adult/*/edit routes
#   - HTML moved out of Python into templates/*.html
#   - PIN hashing no longer depends on the adult name (name-independent),
#     keeping existing accounts working (legacy hashes still accepted)
#   - code review: top-level imports, cached stylesheet, split kid-photo
#     upload/serve routes, unified manage section
# Run:   python3 app.py            (set PORT=xxxx to override)
# Data:  SQLite in ./pocket_money.db ; photos in ./photos/ ; backups in ./backups/

import csv, hashlib, html, hmac, io, math, os, re, secrets, socket, sqlite3, urllib.parse
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
TEMPLATE_DIR = BASE / "templates"
DB_PATH = Path(os.environ.get("POCKET_MONEY_DB", str(BASE / "pocket_money.db")))
PHOTOS = Path(os.environ.get("POCKET_MONEY_PHOTOS", str(BASE / "photos")))
PORT = int(os.environ.get("PORT", "8079"))

def render_template(name, **vars):
    """Render a standalone HTML file from templates/, substituting {{placeholders}}.
    Values are inserted raw - callers pass pre-escaped HTML fragments."""
    txt = (TEMPLATE_DIR / name).read_text(encoding="utf-8")
    def repl(m):
        key = m.group(1)
        if key not in vars:
            raise KeyError("template %s: missing placeholder %s" % (name, m.group(0)))
        return str(vars[key])
    return re.sub(r"\{\{(\w+)\}\}", repl, txt)

MAGIC_OK = {
    "png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
    "gif": lambda b: b.startswith((b"GIF87a", b"GIF89a")),
    "jpg": lambda b: b.startswith(b"\xFF\xD8\xFF"),
    "webp": lambda b: b[:4] == b"RIFF" and b[8:12] == b"WEBP",
}
FORMATS = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}

AVATAR_COLORS = ["#2563eb", "#059669", "#d97706", "#dc2626", "#7c3aed", "#0891b2", "#db2777", "#65a30d"]

DEFAULT_SETTINGS = {
    "app_name": "Pocket Money",
    "app_tagline": "Kids record chores · Grown-ups approve payouts",
    "currency_code": "GBP",
    "currency_symbol": "£",
    "currency_decimals": "2",
    "currency_format": "us",
    "currency_position": "before",
    "allow_recording": "1",
    "exact_timestamps": "0",
    "default_theme": "ocean",
    "default_stats_period": "this_week",
    "allow_camera": "1",
    "max_photo_mb": "5",
    "week_start_day": "saturday",
    "allow_resubmit": "1",
    "week_complete_delete_photos": "1",
    "time_slots": "morning,afternoon,evening",
    "time_slot_required": "1",
    "weeks_default_expanded": "0",
}

TIME_SLOTS = ["morning", "afternoon", "evening"]
TIME_SLOT_LABELS = {"morning": "Morning", "afternoon": "Afternoon", "evening": "Evening"}
TIME_SLOT_ICONS = {"morning": "🌅", "afternoon": "☀️", "evening": "🌆"}

def enabled_time_slots():
    raw = (get_setting("time_slots", "morning,afternoon,evening") or "morning,afternoon,evening")
    slots = [t.strip().lower() for t in raw.split(",")]
    slots = [t for t in TIME_SLOTS if t in slots]
    return slots or list(TIME_SLOTS)

def time_slot_required():
    return get_setting_bool("time_slot_required", True)

# Named themes - the ids here are stored in the cookie / settings.
THEMES = {
    "ocean":    {"label": "Ocean",    "swatch": "#2563eb"},
    "forest":   {"label": "Forest",   "swatch": "#059669"},
    "sunset":   {"label": "Sunset",   "swatch": "#f97316"},
    "lavender": {"label": "Lavender", "swatch": "#7c3aed"},
    "rose":     {"label": "Rose",     "swatch": "#db2777"},
    "midnight": {"label": "Midnight", "swatch": "#38bdf8"},
}
DEFAULT_THEME = "ocean"

# Stats period presets (key, label); "custom" shows start/end date inputs.
STAT_PERIODS = [
    ("today", "Today"),
    ("this_week", "This week so far"),
    ("7", "Last 7 days"),
    ("30", "Last 30 days"),
    ("this_month", "This month"),
    ("last_month", "Last month"),
    ("all", "All time"),
    ("custom", "Custom range..."),
]

# -- week periods (pocket money is paid out weekly) ─────────────────────
DAY_INDEX = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
             "friday": 4, "saturday": 5, "sunday": 6}
WEEK_DAY_LABELS = {k: k.capitalize() for k in DAY_INDEX}

def week_start_day_setting():
    day = (get_setting("week_start_day", "saturday") or "saturday").strip().lower()
    return day if day in DAY_INDEX else "saturday"

def week_start_date(d):
    """Return the date the week period containing date d started on."""
    idx = DAY_INDEX[week_start_day_setting()]
    delta = (d.weekday() - idx) % 7
    return d - timedelta(days=delta)

def week_end_date(d):
    return week_start_date(d) + timedelta(days=6)

def week_label(start):
    end = start + timedelta(days=6)
    return "Week of " + start.strftime("%d %b %Y") + " – " + end.strftime("%d %b %Y")

def group_entries_by_week(entries):
    """Group entries (any order) by the week period of their chore_date.
    Returns [{"start": date, "entries": [entry, ...]}, ...], newest week first;
    entries within a week keep their original (newest-first) order."""
    groups = {}
    for e in entries:
        try:
            d = datetime.strptime(e["chore_date"], "%Y-%m-%d").date()
        except Exception:
            try:
                d = datetime.fromisoformat(e["created_at"]).date()
            except Exception:
                d = datetime.now().date()
        ws = week_start_date(d)
        groups.setdefault(ws.isoformat(), {"start": ws, "entries": []})["entries"].append(e)
    return sorted(groups.values(), key=lambda g: g["start"], reverse=True)

def week_completed_at(week_start):
    """Return the ISO timestamp the week was marked complete, or None."""
    with db() as conn:
        row = conn.execute("SELECT completed_at FROM week_completions WHERE week_start=?",
                           (week_start.isoformat(),)).fetchone()
        return row["completed_at"] if row else None

def backup_dir():
    """Directory where database backups are stored."""
    return Path(os.environ.get("POCKET_MONEY_BACKUP_DIR", str(DB_PATH.parent / "backups")))

def create_backup():
    """Write a timestamped copy of the database to the backups directory.
    Returns the backup filename, or None on failure."""
    try:
        bd = backup_dir()
        bd.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = bd / ("pocket-money-backup-" + ts + ".db")
        src = db()
        try:
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        return dest.name
    except Exception:
        return None

def list_backups():
    """Return [{"name", "size", "mtime"}] newest first."""
    try:
        bd = backup_dir()
        out = []
        for f in bd.glob("pocket-money-backup-*.db"):
            try:
                st = f.stat()
                out.append({"name": f.name, "size": st.st_size, "mtime": st.st_mtime})
            except Exception:
                pass
        out.sort(key=lambda b: b["mtime"], reverse=True)
        return out
    except Exception:
        return []

def complete_week(start, delete_photos=False):
    """Mark a week complete. Any earlier weeks that still have entries (and are
    not yet marked complete) are marked complete too - pocket money is paid out
    weekly, so an unpaid earlier week should not be left dangling once a later
    week is paid out. Photos of earlier weeks are kept; only the target week's
    photos are deleted (when delete_photos is set and the setting is on).
    Returns (auto_completed_weeks, deleted_photo_names, target_already_done)."""
    end = start + timedelta(days=6)
    auto = []
    deleted_photos = []
    with db() as conn:
        rows = conn.execute("SELECT chore_date FROM chores").fetchall()
        weeks_present = {}
        for r in rows:
            try:
                d = datetime.strptime(r["chore_date"], "%Y-%m-%d").date()
            except Exception:
                continue
            weeks_present[week_start_date(d).isoformat()] = week_start_date(d)
        earlier = sorted(ws for ws in weeks_present.values() if ws < start)
        for ws in earlier:
            existing = conn.execute("SELECT completed_at FROM week_completions WHERE week_start=?",
                                    (ws.isoformat(),)).fetchone()
            if not existing:
                conn.execute("INSERT INTO week_completions (week_start, completed_at) VALUES (?,?)",
                             (ws.isoformat(), now_iso()))
                auto.append(ws)
        target_row = conn.execute("SELECT completed_at FROM week_completions WHERE week_start=?",
                                  (start.isoformat(),)).fetchone()
        already_done = bool(target_row)
        if not already_done:
            rows2 = conn.execute(
                "SELECT id, photo FROM chores WHERE chore_date >= ? AND chore_date <= ? AND photo != ''",
                (start.isoformat(), end.isoformat())).fetchall()
            deleted_photos = [r["photo"] for r in rows2]
            if delete_photos:
                conn.execute(
                    "UPDATE chores SET photo='' WHERE chore_date >= ? AND chore_date <= ?",
                    (start.isoformat(), end.isoformat()))
            conn.execute("INSERT INTO week_completions (week_start, completed_at) VALUES (?,?)",
                         (start.isoformat(), now_iso()))
    if delete_photos:
        for photo in deleted_photos:
            try:
                (PHOTOS / photo).unlink(missing_ok=True)
            except Exception:
                pass
    return auto, deleted_photos, already_done

def max_photo_bytes():
    try:
        mb = float(get_setting("max_photo_mb", "5") or "5")
    except Exception:
        mb = 5.0
    mb = max(0.5, min(20.0, mb))
    return int(mb * 1024 * 1024)

def max_photo_mb_str():
    try:
        mb = float(get_setting("max_photo_mb", "5") or "5")
    except Exception:
        mb = 5.0
    mb = max(0.5, min(20.0, mb))
    return "{:g} MB".format(mb)

def camera_zone(prefix, input_id, auto_submit=True):
    """A single photo button + script for a file input.
    One button: it tries the camera first (snapshot + direct upload); if the
    camera is unavailable, denied, or the user picks the fallback link, the
    file picker is opened instead. Either path attaches the photo and submits
    the enclosing form (no two-stage flow)."""
    camera_allowed = get_setting_bool("allow_camera", True)
    if camera_allowed:
        btn_label = "📷 Take photo"
        pick_link = "<a href='#' class='small pick-link' id='" + prefix + "_pick'>or choose an existing photo</a>"
    else:
        btn_label = "Choose photo"
        pick_link = ""
    script = "<script>" + _camera_script(prefix, input_id, auto_submit, camera_allowed) + "</script>"
    return (
        "<div class='camera-zone' id='" + prefix + "_zone'>"
        "<div class='photo-btn-row'>"
        "<button type='button' class='btn camera' id='" + prefix + "_take'>" + btn_label + "</button>"
        + pick_link +
        "</div>"
        "<p class='small camera-status' id='" + prefix + "_status' hidden></p>"
        + ("<video id='" + prefix + "_video' class='camera-video' autoplay playsinline muted hidden></video>"
           "<canvas id='" + prefix + "_canvas' hidden></canvas>" if camera_allowed else "") +
        "</div>" + script
    )

def _camera_script(prefix, input_id, auto_submit=True, camera_allowed=True):
    body = (
        "var zone = document.getElementById('" + prefix + "_zone');"
        "if (!zone) return;"
        "var takeBtn = document.getElementById('" + prefix + "_take');"
        "var pickLink = document.getElementById('" + prefix + "_pick');"
        "var status = document.getElementById('" + prefix + "_status');"
        "var video = document.getElementById('" + prefix + "_video');"
        "var canvas = document.getElementById('" + prefix + "_canvas');"
        "var input = document.getElementById('" + input_id + "');"
        "if (!input) return;"
        "var form = input.closest('form');"
        "var autoSubmit = " + ("true" if auto_submit else "false") + ";"
        "var cameraAllowed = " + ("true" if camera_allowed else "false") + ";"
        "var stream = null;"
        "var busy = false;"
        "var suppressChangeSubmit = false;"
        "function stopStream() {"
        "  if (stream) { stream.getTracks().forEach(function(t){ t.stop(); }); stream = null; }"
        "  if (video) { video.hidden = true; video.srcObject = null; }"
        "}"
        "function setStatus(msg, isErr) {"
        "  if (!status) return;"
        "  status.textContent = msg; status.classList.toggle('err', !!isErr); status.hidden = false;"
        "}"
        "function submitForm() {"
        "  stopStream();"
        "  if (form && autoSubmit) {"
        "    if (form.requestSubmit) form.requestSubmit(); else form.submit();"
        "  }"
        "}"
        "function attachAndSubmit(file) {"
        "  try {"
        "    var dt = new DataTransfer(); dt.items.add(file); input.files = dt.files;"
        "  } catch (e) { setStatus('Could not attach the photo — pick a file instead.', true); return; }"
        "  suppressChangeSubmit = true;"
        "  input.dispatchEvent(new Event('change', { bubbles: true }));"
        "  setTimeout(submitForm, 250);"
        "}"
        "function openPicker(msg) {"
        "  stopStream();"
        "  if (msg) setStatus(msg, true);"
        "  input.click();"
        "}"
        "takeBtn.addEventListener('click', function(){"
        "  if (busy) return; busy = true;"
        "  if (!cameraAllowed) { busy = false; openPicker(); return; }"
        "  setStatus('', false); status.hidden = true;"
        "  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {"
        "    setStatus('Camera is not available in this browser — picking a file instead.', true);"
        "    setTimeout(function(){ busy = false; }, 100);"
        "    openPicker(); return;"
        "  }"
        "  navigator.mediaDevices.getUserMedia({video:{facingMode:'environment'}, audio:false}).then(function(s){"
        "    stream = s; video.srcObject = s; video.hidden = false;"
        "    var started = Date.now();"
        "    var poll = setInterval(function(){"
        "      if (video.videoWidth > 0) {"
        "        clearInterval(poll);"
        "        try {"
        "          canvas.width = video.videoWidth; canvas.height = video.videoHeight;"
        "          var ctx = canvas.getContext('2d');"
        "          ctx.drawImage(video, 0, 0, canvas.width, canvas.height);"
        "          canvas.toBlob(function(blob){"
        "            busy = false;"
        "            if (!blob) { setStatus('Could not capture the photo — picking a file instead.', true); openPicker(); return; }"
        "            var file = new File([blob], 'photo.jpg', { type: 'image/jpeg' });"
        "            setStatus('Photo captured.', false);"
        "            attachAndSubmit(file);"
        "          }, 'image/jpeg', 0.92);"
        "        } catch (e) { busy = false; setStatus('Could not capture the photo — picking a file instead.', true); openPicker(); }"
        "      } else if (Date.now() - started > 3000) {"
        "        clearInterval(poll); busy = false;"
        "        stopStream();"
        "        setStatus('Camera started but produced no image — picking a file instead.', true);"
        "        openPicker();"
        "      }"
        "    }, 100);"
        "  }).catch(function(err){"
        "    busy = false;"
        "    var msg = 'Camera unavailable — picking a file instead.';"
        "    if (err && err.name === 'NotAllowedError') msg = 'Camera access was denied — picking a file instead.';"
        "    else if (err && err.name === 'NotFoundError') msg = 'No camera was found — picking a file instead.';"
        "    else if (err && err.name === 'NotReadableError') msg = 'Camera is in use by another app — picking a file instead.';"
        "    openPicker(msg);"
        "  });"
        "});"
        "if (pickLink) pickLink.addEventListener('click', function(e){ e.preventDefault(); stopStream(); openPicker(); });"
        "input.addEventListener('change', function(){"
        "  if (suppressChangeSubmit) { suppressChangeSubmit = false; return; }"
        "  if (input.files && input.files[0]) setTimeout(submitForm, 250);"
        "});"
    )
    return (
        "(function(){ var boot = function(){ " + body + " };"
        " if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot(); })();"
    )

def stat_period_range(period, start_raw, end_raw):
    """Return (start_date, end_date) inclusive as date objects, or (None, None) for all time."""
    today = datetime.now().date()
    if period == "today":
        return today, today
    if period == "this_week":
        return week_start_date(today), today
    if period == "7":
        return today - timedelta(days=6), today
    if period == "30":
        return today - timedelta(days=29), today
    if period == "this_month":
        return today.replace(day=1), today
    if period == "last_month":
        first_this = today.replace(day=1)
        last_this = first_this - timedelta(days=1)
        return last_this.replace(day=1), last_this
    if period == "custom":
        try:
            s = datetime.strptime(start_raw, "%Y-%m-%d").date() if start_raw else None
        except Exception:
            s = None
        try:
            e = datetime.strptime(end_raw, "%Y-%m-%d").date() if end_raw else None
        except Exception:
            e = None
        if not s or not e:
            return None, None
        if s > e:
            s, e = e, s
        return s, e
    return None, None

def parse_chore_value(raw, decimals):
    """Parse a chore value entered by a grown-up.
    A bare whole number is treated as minor units (20 -> 20p/cents);
    a number with a decimal separator is treated as major units (2.50 -> 2.50).
    Returns minor units (int) or None.
    """
    try:
        dec = int(decimals or 2)
    except Exception:
        dec = 2
    dec = max(0, min(4, dec))
    txt = (raw or "").strip().replace(",", ".")
    if not txt:
        return None
    try:
        if "." in txt:
            return int(round(float(txt) * 10 ** dec))
        # bare whole number -> minor units (e.g. 20 -> 20p)
        return int(round(float(txt)))
    except Exception:
        return None

def theme_cookie_head_script(default_theme):
    js = (
        "document.documentElement.dataset.theme=(function(){try{"
        "var m=document.cookie.match(/(?:^|;\\s*)pm_theme=([^;]+)/);"
        "var t=m?decodeURIComponent(m[1]):'__DEFAULT__';"
        "var valid=['ocean','forest','sunset','lavender','rose','midnight'];"
        "if(valid.indexOf(t)===-1)t='__DEFAULT__';"
        "return t;}catch(e){return '__DEFAULT__';}})();"
    )
    return "<script>" + js.replace("__DEFAULT__", default_theme) + "</script>"

CHART_COLORS = [
    "#2563eb", "#059669", "#f97316", "#db2777", "#7c3aed", "#0891b2",
    "#65a30d", "#dc2626", "#d97706", "#4f46e5", "#0d9488", "#9333ea",
]

def chore_color_map(values):
    """values: {chore_name: value}. Returns {chore_name: color}, assigned in
    descending-value order so the most common chores get the first colours."""
    ordered = sorted(values.items(), key=lambda kv: -kv[1])
    return {name: CHART_COLORS[i % len(CHART_COLORS)] for i, (name, _) in enumerate(ordered)}

def chart_bars(items, colors=None, fmt=None, color="var(--brand)"):
    """items: [(label, value)]. Renders a CSS-bar list. fmt: callable minor -> str.
    colors: optional {label: hex color}; falls back to `color`."""
    items = [(str(l), float(v)) for l, v in items]
    if not items:
        return "<div class='empty small'>No data yet.</div>"
    total = max(v for _, v in items) or 0.0001
    total = max(total, 0.0001)
    rows = []
    for label, value in items:
        pct = max(2.0, min(100.0, value / total * 100.0)) if value else 0.0
        val_txt = fmt(int(value)) if fmt else ("{:.0f}".format(value))
        bar_color = (colors or {}).get(label, color)
        rows.append(
            "<div class='chart-row' title='" + esc(label) + ": " + esc(val_txt) + "'>"
            "<div class='chart-label' title='" + esc(label) + "'>" + esc(label) + "</div>"
            "<div class='chart-barwrap'><div class='chart-bar' style='width:" + "{:.1f}".format(pct) + "%;background:" + bar_color + "'></div></div>"
            "<div class='chart-value'>" + val_txt + "</div>"
            "</div>"
        )
    return "<div class='chart'>" + "".join(rows) + "</div>"

def donut(segments):
    """segments: [(label, value, color)]. Returns inline SVG donut."""
    total = sum(v for _, v, _ in segments)
    if total <= 0:
        return "<div class='empty small'>No data yet.</div>"
    radius = 42
    circ = 2 * 3.141592653589793 * radius
    offset = 0
    parts = []
    for label, value, color in segments:
        frac = value / total
        dash = circ * frac
        parts.append(
            '<circle cx="50" cy="50" r="' + str(radius) + '" fill="none" stroke="' + color + '" stroke-width="16" '
            'stroke-dasharray="' + "{:.2f} {:.2f}".format(dash, circ - dash) + '" stroke-dashoffset="' + "{:.2f}".format(-offset) + '">'
            "<title>" + esc(label) + ": " + str(value) + " (" + "{:.1f}".format(frac * 100.0) + "%)</title></circle>"
        )
        offset += dash
    center = '<text x="50" y="50" text-anchor="middle" dominant-baseline="middle" class="donut-center">' + str(total) + '</text>'
    legend = "".join(
        "<span class='legend-item'><span class='legend-dot' style='background:" + color + "'></span>" + esc(label) + " (" + str(value) + ")</span>"
        for label, value, color in segments
    )
    return (
        '<div class="donut-wrap">'
        '<svg viewBox="0 0 100 100" class="donut-svg" role="img" aria-label="Status breakdown">'
        '<circle cx="50" cy="50" r="' + str(radius) + '" fill="none" stroke="var(--line)" stroke-width="16"></circle>'
        + "".join(parts) + center + "</svg>"
        '<div class="donut-legend">' + legend + "</div></div>"
    )

def pie(segments, fmt=None):
    """segments: [(label, value, color)]. Filled SVG pie with legend + tooltips."""
    fmt = fmt or (lambda v: "{:.0f}".format(v))
    segments = [(str(l), float(v), c) for l, v, c in segments if v > 0]
    total = sum(v for _, v, _ in segments)
    if total <= 0:
        return "<div class='empty small'>No data yet.</div>"
    radius = 42
    # a single segment is a full circle (a degenerate arc would not render)
    if len(segments) == 1:
        label, value, color = segments[0]
        pct = 100.0
        tooltip = "{:.1f}% of total — ".format(pct) + fmt(int(value))
        parts = ['<circle cx="50" cy="50" r="' + str(radius) + '" fill="' + color + '" title="'
                 + esc(label) + ': ' + esc(tooltip) + '"></circle>']
        legend = "".join(
            "<span class='legend-item' title='" + esc(l) + "'><span class='legend-dot' style='background:" + c + "'></span>"
            + esc(l) + " (" + esc(fmt(int(v))) + ", " + esc("{:.1f}%".format(v / total * 100.0)) + ")</span>"
            for l, v, c in segments
        )
        return (
            '<div class="donut-wrap">'
            '<svg viewBox="0 0 100 100" class="donut-svg pie-svg" role="img" aria-label="Chore type breakdown">'
            + "".join(parts)
            + "</svg>"
            '<div class="donut-legend">' + legend + "</div></div>"
        )
    parts = []
    angle = -90.0
    for label, value, color in segments:
        frac = value / total
        a0 = angle
        a1 = angle + frac * 360.0
        angle = a1
        p0x = 50 + radius * math.cos(math.radians(a0))
        p0y = 50 + radius * math.sin(math.radians(a0))
        p1x = 50 + radius * math.cos(math.radians(a1))
        p1y = 50 + radius * math.sin(math.radians(a1))
        large = 1 if (a1 - a0) > 180.0 else 0
        pct = frac * 100.0
        tooltip = "{:.1f}% of total — ".format(pct) + fmt(int(value))
        d = "M 50 50 L {:.2f} {:.2f} A {:.2f} {:.2f} 0 {} 1 {:.2f} {:.2f} Z".format(p0x, p0y, radius, radius, large, p1x, p1y)
        parts.append(
            '<path d="' + d + '" fill="' + color + '" '
            'title="' + esc(label) + ': ' + esc(tooltip) + '"></path>'
        )
    legend = "".join(
        "<span class='legend-item' title='" + esc(label) + "'><span class='legend-dot' style='background:" + color + "'></span>"
        + esc(label) + " (" + esc(fmt(int(value))) + ", " + esc("{:.1f}%".format(value / total * 100.0)) + ")</span>"
        for label, value, color in segments
    )
    return (
        '<div class="donut-wrap">'
        '<svg viewBox="0 0 100 100" class="donut-svg pie-svg" role="img" aria-label="Chore type breakdown">'
        + "".join(parts)
        + "</svg>"
        '<div class="donut-legend">' + legend + "</div></div>"
    )

def day_chart(days, colors=None, fmt=None):
    """days: [{"label": str, "segments": [(chore, value), ...], "total": int}], oldest first.
    Stacked vertical bar chart with per-chore segments + tooltips."""
    if not days:
        return "<div class='empty small'>Nothing in this period.</div>"
    totals = [d["total"] for d in days]
    max_value = max(totals) or 1
    fmt = fmt or (lambda v: "{:.0f}".format(v))
    bars = []
    for d in days:
        value = d["total"]
        pct = max(3.0, value / max_value * 100.0) if value else 3.0
        segs = []
        for name, seg_value in d["segments"]:
            if seg_value <= 0:
                continue
            seg_pct = seg_value / value * 100.0 if value else 0.0
            color = (colors or {}).get(name, "var(--brand)")
            segs.append(
                "<div class='day-seg' style='height:" + "{:.2f}".format(seg_pct) + "%;background:" + color + "' "
                "title='" + esc(name) + ": " + esc(fmt(int(seg_value))) + "'></div>"
            )
        breakdown = ", ".join(esc(name) + " " + esc(fmt(int(v))) for name, v in d["segments"] if v > 0)
        bars.append(
            "<div class='day-bar-wrap' title='" + esc(d["label"]) + ": " + esc(fmt(int(value))) + " (" + breakdown + ")'>"
            "<div class='day-bar' style='height:" + "{:.1f}".format(pct) + "%'>" + "".join(segs) + "</div>"
            "<div class='day-label'>" + esc(d["label"]) + "</div>"
            "</div>"
        )
    return "<div class='day-chart'>" + "".join(bars) + "</div>"

def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS chores (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kid TEXT NOT NULL, chore TEXT NOT NULL,
            description TEXT DEFAULT '',
            chore_date TEXT NOT NULL, photo TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            reason TEXT DEFAULT '', note TEXT DEFAULT '',
            value INTEGER DEFAULT 0,
            no_resubmit INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS kid_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            modifier REAL DEFAULT 1.0,
            photo TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS chore_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            value INTEGER DEFAULT 0,
            description TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS adults (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            pin_hash TEXT NOT NULL,
            session_token TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS week_completions (
            week_start TEXT PRIMARY KEY,
            completed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chore_suggestions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kid TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            value INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            rationale TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """)
        # migrations (a fresh v5 database gets everything from the script above)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(chores)")}
        if "no_resubmit" not in cols:
            conn.execute("ALTER TABLE chores ADD COLUMN no_resubmit INTEGER NOT NULL DEFAULT 0")
        if "time_slot" not in cols:
            conn.execute("ALTER TABLE chores ADD COLUMN time_slot TEXT NOT NULL DEFAULT ''")
        chore_cols = {r["name"] for r in conn.execute("PRAGMA table_info(chore_list)")}
        if "description" not in chore_cols:
            conn.execute("ALTER TABLE chore_list ADD COLUMN description TEXT DEFAULT ''")
    PHOTOS.mkdir(parents=True, exist_ok=True)

def esc(s): return html.escape(str(s), quote=True)
def now_iso(): return datetime.now().isoformat(timespec="seconds")
# -- settings -------------------------------------------------------
def get_setting(key, default=""):
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

def get_settings():
    out = {}
    for k, v in DEFAULT_SETTINGS.items():
        out[k] = get_setting(k, v)
    return out

def get_setting_bool(key, default=False):
    return get_setting(key, "1" if default else "0") not in ("0", "false", "no", "")

def group_int(n, sep):
    s = str(abs(int(n)))
    groups = []
    while s:
        groups.append(s[-3:]); s = s[:-3]
    return sep.join(reversed(groups))

def fmt_money(minor):
    s = get_settings()
    try: dec = int(s.get("currency_decimals") or 2)
    except Exception: dec = 2
    dec = max(0, min(4, dec))
    try: minor = int(minor or 0)
    except Exception: minor = 0
    sym = (s.get("currency_symbol") or "£").strip() or "£"
    sign = "-" if minor < 0 else ""
    amt = abs(minor)
    factor = 10 ** dec
    whole = amt // factor
    frac = amt % factor
    fmt = s.get("currency_format") or "us"
    sep_k, sep_d = (",", ".") if fmt == "us" else (".", ",")
    whole_s = group_int(whole, sep_k)
    composed = whole_s
    if dec > 0:
        composed += sep_d + str(frac).zfill(dec)
    if (s.get("currency_position") or "before") == "after":
        return sign + composed + " " + sym
    return sign + sym + composed

def avatar_svg(name, size=72):
    name = (name or "?").strip() or "?"
    initials = "".join(w[0] for w in name.split()[:2]).upper() or "?"
    color = AVATAR_COLORS[int(hashlib.md5(name.encode('utf-8')).hexdigest(), 16) % len(AVATAR_COLORS)]
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="{s}" height="{s}" viewBox="0 0 {s} {s}">'
        '<circle cx="{s2}" cy="{s2}" r="{s2}" fill="{c}"/>'
        '<text x="50%" y="52%" font-family="system-ui, sans-serif" font-size="{f}" font-weight="700" '
        'fill="#ffffff" text-anchor="middle" dominant-baseline="middle">{i}</text></svg>'
    ).format(s=size, s2=size/2, c=color, f=size/2.4, i=esc(initials))
    return "data:image/svg+xml;utf8," + urllib.parse.quote(svg)

def avatar_html(kid, size=72, extra=""):
    if kid and kid["photo"]:
        return '<img class="avatar" src="/kidphoto/{}" alt="{}" width="{}" height="{}" {}>'.format(
            kid["id"], esc(kid["name"]), size, size, extra)
    name = kid["name"] if kid else "?"
    return '<img class="avatar" src="{}" alt="{}" width="{}" height="{}" {}>'.format(
        avatar_svg(name, size), esc(name), size, size, extra)

# -- data queries -----------------------------------------------------
def kids_detail():
    with db() as conn:
        return conn.execute("SELECT id, name, modifier, photo FROM kid_list ORDER BY name").fetchall()

def get_kid(name):
    with db() as conn:
        return conn.execute("SELECT id, name, modifier, photo FROM kid_list WHERE name=?", (name,)).fetchone()

def get_kids():
    with db() as conn:
        return [r["name"] for r in conn.execute("SELECT name FROM kid_list ORDER BY name")]

def chores_detail():
    with db() as conn:
        return conn.execute("SELECT id, name, value, description FROM chore_list ORDER BY name").fetchall()

def get_chore(name):
    with db() as conn:
        return conn.execute("SELECT id, name, value, description FROM chore_list WHERE name=?", (name,)).fetchone()

def get_chore_list():
    with db() as conn:
        return [r["name"] for r in conn.execute("SELECT name FROM chore_list ORDER BY name")]

def get_entries(status=None, kid=None):
    q = "SELECT * FROM chores"
    conds, args = [], []
    if status:
        conds.append("status = ?"); args.append(status)
    if kid:
        conds.append("kid = ?"); args.append(kid)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY created_at DESC"
    with db() as conn:
        return conn.execute(q, args).fetchall()

def get_adults():
    with db() as conn:
        return conn.execute("SELECT id, name FROM adults ORDER BY name").fetchall()

def get_adult_with_hash(name):
    with db() as conn:
        return conn.execute("SELECT id, name, pin_hash FROM adults WHERE name=?", (name,)).fetchone()

# -- auth -------------------------------------------------------------
def pin_hash(pin):
    """Name-independent PIN hash. Grown-up names can be edited without
    invalidating their PINs."""
    return hashlib.sha256(("adult-v11:" + pin).encode()).hexdigest()

def legacy_pin_hash(name, pin):
    """Hashes from older versions (before name-independent PIN hashing)."""
    return hashlib.sha256(("adult-v3:" + name + ":" + pin).encode()).hexdigest()

def verify_pin(pin, name, stored_hash):
    """Check a PIN against a stored hash, accepting legacy name-dependent hashes."""
    if stored_hash and hmac.compare_digest(pin_hash(pin), stored_hash):
        return True
    if stored_hash and hmac.compare_digest(legacy_pin_hash(name, pin), stored_hash):
        return True
    return False

def get_adult_from_request(handler):
    token = handler.get_cookie("adult_auth")
    if not token:
        return None
    try:
        name_q, sig = token.split(":", 1)
        name = urllib.parse.unquote(name_q)
    except ValueError:
        return None
    with db() as conn:
        row = conn.execute("SELECT id, name, session_token FROM adults WHERE name=?", (name,)).fetchone()
    if not row:
        return None
    if not sig or not hmac.compare_digest(sig, row["session_token"] or ""):
        return None
    return row

# -- misc helpers ------------------------------------------------------
def friendly_time(iso):
    try:
        dt = datetime.fromisoformat(iso)
    except Exception:
        return str(iso)
    now = datetime.now()
    day = dt.date()
    if day == now.date():
        prefix = "Today"
    elif day == now.date() - timedelta(days=1):
        prefix = "Yesterday"
    else:
        prefix = dt.strftime("%A")
    h = dt.hour
    part = "morning" if h < 12 else ("afternoon" if h < 17 else "evening")
    return prefix + " " + part

def format_timestamp_full(iso):
    try:
        return datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(iso)

def parse_form(handler, max_bytes=64 * 1024):
    n = int(handler.headers.get("content-length") or 0)
    if n <= 0: return {}
    if n > max_bytes: raise ValueError("request body too large")
    body = handler.rfile.read(n)
    return urllib.parse.parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)

def field(form, name, default=""):
    v = form.get(name)
    return v[0].strip() if v else default

def parse_multipart(handler):
    n = int(handler.headers.get("content-length") or 0)
    if n <= 0:
        raise ValueError("empty upload")
    if n > max_photo_bytes() + 1024 * 1024:
        raise ValueError("upload too large")
    body = handler.rfile.read(n)
    ct = handler.headers.get("content-type", "")
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ct)
    if not m:
        raise ValueError("missing multipart boundary")
    boundary = (m.group(1) or m.group(2)).strip()
    fields = {}
    for chunk in body.split(b"--" + boundary.encode()):
        chunk = chunk.strip(b"\r\n")
        if not chunk:
            continue
        if chunk.endswith(b"--"):
            chunk = chunk[:-2].rstrip(b"\r\n")
        if not chunk:
            continue
        head_b, _, content = chunk.partition(b"\r\n\r\n")
        if not head_b:
            continue
        head_txt = head_b.decode("utf-8", "replace")
        cd = ""
        for line in head_txt.split("\r\n"):
            low = line.lower()
            if low.startswith("content-disposition:"):
                cd = line.split(":", 1)[1].strip()
        name_m = re.search(r'name="([^"]+)"', cd)
        if not name_m:
            continue
        fname_m = re.search(r'filename="([^"]*)"', cd)
        name = name_m.group(1)
        if fname_m and fname_m.group(1):
            fields[name] = ("file", os.path.basename(fname_m.group(1)), content)
        else:
            fields[name] = ("text", "", content.decode("utf-8", "replace"))
    return fields

def detect_image(filename, data):
    ext = os.path.splitext(filename)[1].lower().lstrip(".")
    if ext == "jpeg":
        ext = "jpg"
    if ext in MAGIC_OK and MAGIC_OK[ext](data):
        return ext
    for kind, check in MAGIC_OK.items():
        if check(data):
            return kind
    return None

def lan_ips():
    ips = set()
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            ips.add(ip)
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            ips.add(ip)
    except Exception:
        pass
    if not ips:
        ips.add("127.0.0.1")
    return sorted(ips)
_CSS_CACHE = None
_CSS_MTIME = None

def css():
    """Stylesheet, cached per file mtime (keeps dev edits visible)."""
    global _CSS_CACHE, _CSS_MTIME
    try:
        st = (BASE / "style.css").stat()
        if _CSS_CACHE is not None and _CSS_MTIME == st.st_mtime:
            return _CSS_CACHE
        _CSS_CACHE = (BASE / "style.css").read_text()
        _CSS_MTIME = st.st_mtime
        return _CSS_CACHE
    except Exception:
        return ""

def manage_section():
    return render_template("_manage.html")

def nav_html(adult, settings, theme=None):
    active_theme = theme or settings.get("default_theme") or "ocean"
    if active_theme not in THEMES:
        active_theme = "ocean"
    options = "".join(
        "<option value='" + key + "' " + ("selected" if key == active_theme else "") + ">" + esc(T["label"]) + "</option>"
        for key, T in THEMES.items())
    switcher = (
        "<select class='theme-select' id='theme-select' title='Switch theme' aria-label='Switch theme' "
        "onchange='applyTheme(this.value)'>" + options + "</select>"
        "<script>function applyTheme(t){document.documentElement.dataset.theme=t;"
        "try{document.cookie='pm_theme='+encodeURIComponent(t)+'; Path=/; Max-Age=31536000; SameSite=Lax';}catch(e){}}</script>"
    )
    if adult:
        links = (
            "<a href='/'>Home</a>"
            "<a href='/adult'>Approvals</a>"
            "<a href='/adult/suggestions'>Suggestions</a>"
            "<a href='/adult/weeks'>Weeks</a>"
            "<a href='/stats'>Stats</a>"
            "<a href='/adult/backups'>Backups</a>"
            "<a href='/adult/settings'>Settings</a>"
        )
        logout_form = "<form method='post' action='/adult/logout' style='margin:0'><button class='btn ghost small' type='submit'>Sign out</button></form>"
    else:
        recording = get_setting_bool("allow_recording", True)
        links = "<a href='/'>Home</a>"
        if recording:
            links += "<a href='/add'>Record a chore</a>"
        links += "<a href='/mine'>My chores</a><a href='/suggest'>Suggest a chore</a><a href='/stats'>Stats</a><a href='/adult'>Grown-up sign in</a>"
        logout_form = ""
    return render_template("_nav.html", links=links, switcher=switcher, logout_form=logout_form)

def page(title, body, adult=None, theme=None):
    settings = get_settings()
    default_theme = settings.get("default_theme") or "ocean"
    active_theme = theme or default_theme
    if active_theme not in THEMES:
        active_theme = default_theme
    app_name = (settings.get("app_name") or "Pocket Money").strip() or "Pocket Money"
    app_tagline = (settings.get("app_tagline") or "").strip()
    tagline_html = '<p>' + esc(app_tagline) + '</p>' if app_tagline else ''
    return render_template(
        "base.html",
        active_theme=esc(active_theme),
        title=esc(title),
        app_name=esc(app_name),
        tagline_html=tagline_html,
        head_script=theme_cookie_head_script(default_theme),
        css=css(),
        nav=nav_html(adult, settings, theme),
        content=body,
    )

def delete_form(e):
    return "<form method='post' action='/adult/delete/" + str(e["id"]) + "' style='margin-top:10px' " \
        + "onsubmit='return confirm(\"Delete this entry permanently?\");'>" \
        + "<button class='btn bad small' type='submit'>Delete entry</button></form>"

def render_entry(e, show_actions=False, show_delete=False, kid_view=False, resubmit=True, show_block_form=False):
    status = e["status"]
    status_label = {"pending": "⏳ Pending", "approved": "✅ Approved", "rejected": "❌ Rejected"}.get(status, status)
    photo_html = ""
    if e["photo"]:
        photo_html = '<img src="/photo/' + str(e["id"]) + '" alt="chore photo">'
    blocked = _no_resubmit(e)
    actions = ""
    if show_actions and status == "pending":
        actions = (
            '<div class="right">'
            + '<form method="post" action="/adult/approve/' + str(e["id"]) + '" class="inline">'
            + '<input type="text" name="note" placeholder="Optional note" maxlength="300">'
            + '<button class="btn ok small" type="submit">Approve</button>'
            + '</form>'
            + '<form method="post" action="/adult/reject/' + str(e["id"]) + '" class="inline">'
            + '<input type="text" name="reason" placeholder="Reason for rejection (required)" required maxlength="400">'
            + '<button class="btn bad small" type="submit">Reject</button>'
            + '</form>'
            + '</div>'
        )
    else:
        bits = []
        if status == "rejected" and e["reason"]:
            bits.append('<div class="warn small">Reason: ' + esc(e["reason"]) + "</div>")
        elif status == "approved" and e["note"]:
            bits.append('<div class="notice small">Note: ' + esc(e["note"]) + "</div>")
        if status == "rejected" and kid_view:
            if resubmit and get_setting_bool("allow_resubmit", True) and not blocked:
                bits.append(
                    '<form method="post" action="/resubmit/' + str(e["id"]) + '" class="inline" style="margin-top:8px">'
                    '<button class="btn small" type="submit">🔄 Re-submit</button>'
                    '<span class="small">Fix the chore, then re-submit it — a grown-up will review it again.</span>'
                    '</form>'
                )
            elif blocked:
                bits.append('<div class="small" style="margin-top:6px">⛔ Re-submit is blocked by a grown-up.</div>')
            else:
                bits.append('<div class="small" style="margin-top:6px">Re-submissions are turned off in settings.</div>')
        if status == "rejected" and show_block_form:
            if blocked:
                confirm_msg = "Allow kids to re-submit this chore?"
                btn_class = "ghost"
                btn_label = "🔓 Allow re-submit"
                hidden_val = "0"
            else:
                confirm_msg = "Block this submission from being re-submitted?"
                btn_class = "bad"
                btn_label = "🚫 Block re-submit"
                hidden_val = "1"
            bits.append(
                '<form method="post" action="/adult/no-resubmit/' + str(e["id"]) + '" class="inline" style="margin-top:8px" '
                + "onsubmit='return confirm(\"" + confirm_msg + "\");'>"
                + '<input type="hidden" name="blocked" value="' + hidden_val + '">'
                + '<button class="btn ' + btn_class + ' small" type="submit">' + btn_label + '</button>'
                + '</form>'
            )
        actions = "".join(bits)
    try:
        time_slot = (e["time_slot"] or "").strip().lower()
    except Exception:
        time_slot = ""
    slot_tag = ""
    if time_slot in TIME_SLOT_LABELS:
        slot_tag = '<span class="tag slot">' + TIME_SLOT_ICONS[time_slot] + " " + esc(TIME_SLOT_LABELS[time_slot]) + "</span>"
    description_html = "<div class='desc'>" + esc(e["description"]) + "</div>" if e["description"] else ""
    delete_html = delete_form(e) if show_delete else ""
    full_ts = format_timestamp_full(e["created_at"])
    exact = get_setting_bool("exact_timestamps", False)
    friendly = friendly_time(e["created_at"]) if (kid_view and not exact) else full_ts
    ts_html = '<span title="{}">{}</span>'.format(esc(full_ts), esc(friendly))
    val_html = '<span class="tag value">' + esc(fmt_money(e["value"])) + '</span>' if e["value"] else ""
    blocked_tag = '<span class="tag block">🚫 No re-submit</span>' if (blocked and not kid_view) else ""
    return render_template(
        "_entry.html",
        photo_html=photo_html,
        kid=esc(e["kid"]),
        status=esc(status),
        status_label=esc(status_label),
        slot_tag=slot_tag,
        val_html=val_html,
        blocked_tag=blocked_tag,
        chore=esc(e["chore"]),
        chore_date=esc(e["chore_date"]),
        ts_html=ts_html,
        description_html=description_html,
        actions_html=actions,
        delete_html=delete_html,
    )

def _no_resubmit(e):
    try:
        return bool(e["no_resubmit"])
    except Exception:
        return False

def qs_get(qs, name, default=""):
    v = qs.get(name)
    return v[0] if v else default

def qs_err(handler):
    """Read ?err= from the current request (used by manage pages that echo back errors)."""
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    return qs_get(qs, "err")

def err_html_for(handler):
    err = qs_err(handler)
    return ("<div class='warn'>" + esc(err) + "</div>") if err else ""
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PocketMoney/11.0"

    def log_message(self, *a):
        pass

    def _send(self, code, body, content_type="text/html; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in dict(extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def html_page(self, title, body, code=200, adult=None):
        cookie = self.get_cookie("pm_theme")
        theme = None
        if cookie:
            try:
                cookie = urllib.parse.unquote(cookie)
            except Exception:
                pass
            if cookie in THEMES:
                theme = cookie
        self._send(code, page(title, body, adult, theme=theme))

    def redirect(self, location, status=303, extra=None):
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for k, v in dict(extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def get_cookie(self, name):
        hdr = self.headers.get("Cookie", "")
        for part in hdr.split(";"):
            kv = part.strip().split("=", 1)
            if len(kv) == 2 and kv[0] == name:
                return kv[1]
        return None

    # -- routing --
    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/":
                return self.route_home()
            if path == "/add":
                return self.route_add_form(qs)
            if path == "/mine":
                return self.route_mine(qs)
            if path == "/stats":
                return self.route_stats(qs)
            if path == "/stats/export":
                return self.route_stats_export(qs)
            if path == "/adult":
                return self.route_adult(qs)
            if path == "/adult/settings":
                return self.route_settings()
            if path == "/suggest":
                return self.route_suggest(qs)
            if path == "/adult/suggestions":
                return self.route_adult_suggestions(qs)
            if path == "/adult/chores":
                return self.route_manage_chores()
            m = re.match(r"^/adult/chores/edit/(\d+)$", path)
            if m:
                return self.route_edit_chore_get(int(m.group(1)))
            m = re.match(r"^/adult/kids/edit/(\d+)$", path)
            if m:
                return self.route_edit_kid_get(int(m.group(1)))
            m = re.match(r"^/adult/adults/edit/(\d+)$", path)
            if m:
                return self.route_edit_adult_get(int(m.group(1)))
            if path == "/adult/kids":
                return self.route_manage_kids()
            if path == "/adult/adults":
                return self.route_manage_adults()
            if path == "/adult/week-complete":
                return self.route_week_complete(qs)
            if path == "/adult/weeks":
                return self.route_weeks(qs)
            if path == "/adult/backups":
                return self.route_backups(qs)
            m = re.match(r"^/adult/backups/download/(pocket-money-backup-[\w-]+\.db)$", path)
            if m:
                return self.route_backup_download(m.group(1))
            m = re.match(r"^/photo/(\d+)$", path)
            if m:
                return self.route_photo(int(m.group(1)))
            m = re.match(r"^/kidphoto/(\d+)$", path)
            if m:
                return self.route_serve_kid_photo(int(m.group(1)))
            return self.html_page("Not found", render_template("not_found.html"), 404)
        except BrokenPipeError:
            pass
        except Exception as e:
            self.html_page("Error", "<div class='card warn'>Server error: " + esc(e) + "</div>", 500)

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            if path == "/add":
                return self.route_add()
            if path == "/adult/setup":
                return self.route_adult_setup()
            if path == "/adult/login":
                return self.route_adult_login()
            if path == "/adult/logout":
                adult = get_adult_from_request(self)
                if adult:
                    with db() as conn:
                        conn.execute("UPDATE adults SET session_token='' WHERE id=?", (adult["id"],))
                return self.redirect("/", 303, [("Set-Cookie", "adult_auth=; Path=/; Max-Age=0")])
            if path == "/adult/settings":
                return self.route_update_settings()
            m = re.match(r"^/adult/approve/(\d+)$", path)
            if m:
                return self.route_approve(int(m.group(1)))
            m = re.match(r"^/adult/reject/(\d+)$", path)
            if m:
                return self.route_reject(int(m.group(1)))
            m = re.match(r"^/adult/delete/(\d+)$", path)
            if m:
                return self.route_delete_entry(int(m.group(1)))
            m = re.match(r"^/adult/no-resubmit/(\d+)$", path)
            if m:
                return self.route_no_resubmit(int(m.group(1)))
            m = re.match(r"^/resubmit/(\d+)$", path)
            if m:
                return self.route_resubmit(int(m.group(1)))
            if path == "/adult/week-complete":
                return self.route_week_complete_post()
            if path == "/adult/weeks/complete":
                return self.route_weeks_complete_post()
            if path == "/adult/backups/create":
                return self.route_backup_create()
            if path == "/suggest":
                return self.route_suggest_submit()
            m = re.match(r"^/suggest/(\d+)/update$", path)
            if m:
                return self.route_suggestion_update(int(m.group(1)))
            if path == "/adult/chores/add":
                return self.route_add_chore()
            m = re.match(r"^/adult/suggestions/(\d+)/approve$", path)
            if m:
                return self.route_suggestion_approve(int(m.group(1)))
            m = re.match(r"^/adult/suggestions/(\d+)/disagree$", path)
            if m:
                return self.route_suggestion_disagree(int(m.group(1)))
            m = re.match(r"^/adult/suggestions/(\d+)/delete$", path)
            if m:
                return self.route_suggestion_delete(int(m.group(1)))
            m = re.match(r"^/adult/chores/delete/(\d+)$", path)
            if m:
                return self.route_delete_chore(int(m.group(1)))
            m = re.match(r"^/adult/chores/value/(\d+)$", path)
            if m:
                return self.route_update_chore_value(int(m.group(1)))
            if path == "/adult/kids/add":
                return self.route_add_kid()
            m = re.match(r"^/adult/chores/edit/(\d+)$", path)
            if m:
                return self.route_edit_chore(int(m.group(1)))
            m = re.match(r"^/adult/kids/edit/(\d+)$", path)
            if m:
                return self.route_edit_kid(int(m.group(1)))
            m = re.match(r"^/adult/adults/edit/(\d+)$", path)
            if m:
                return self.route_edit_adult(int(m.group(1)))
            m = re.match(r"^/adult/kids/delete/(\d+)$", path)
            if m:
                return self.route_delete_kid(int(m.group(1)))
            m = re.match(r"^/adult/kids/modifier/(\d+)$", path)
            if m:
                return self.route_update_kid_modifier(int(m.group(1)))
            m = re.match(r"^/adult/kids/photo/(\d+)$", path)
            if m:
                return self.route_kid_photo_upload(int(m.group(1)))
            m = re.match(r"^/adult/kids/photo/delete/(\d+)$", path)
            if m:
                return self.route_kid_photo_delete(int(m.group(1)))
            if path == "/adult/adults/add":
                return self.route_add_adult()
            m = re.match(r"^/adult/adults/delete/(\d+)$", path)
            if m:
                return self.route_delete_adult(int(m.group(1)))
            return self.html_page("Not found", render_template("not_found.html"), 404)
        except BrokenPipeError:
            pass
        except Exception as e:
            self.html_page("Error", "<div class='card warn'>Server error: " + esc(e) + "</div>", 500)

    # -- routes: pages --
    def route_home(self):
        adult = get_adult_from_request(self)
        kids = kids_detail()
        chores = get_chore_list()
        entries = get_entries()
        pending = sum(1 for e in entries if e["status"] == "pending")
        approved = sum(1 for e in entries if e["status"] == "approved")
        rejected = sum(1 for e in entries if e["status"] == "rejected")
        earned = sum(int(e["value"] or 0) for e in entries if e["status"] == "approved")
        if adult:
            # grown-ups don't record chores — show the approvals dashboard
            body = render_template(
                "home_adult.html",
                pending=pending,
                approved=approved,
                rejected=rejected,
                earned=esc(fmt_money(earned)),
                manage_section=manage_section(),
            )
            return self.html_page("Home", body, adult=adult)

        if kids:
            kid_line = "<div class='avatar-row'>" + "".join(
                "<a class='avatar-link' href='/mine?name=" + urllib.parse.quote(k["name"]) + "' title='" + esc(k["name"]) + "'>"
                + avatar_html(k, 72) + "<span class='avatar-name'>" + esc(k["name"]) + "</span></a>"
                for k in kids) + "</div>"
        else:
            kid_line = "<div class='notice'>No kids added yet — a grown-up must add kids (Grown-up sign in → Manage kids).</div>"
        if chores:
            chore_line = "<p class='small'>{n} chore type(s): {names}</p>".format(n=len(chores), names=", ".join(esc(c) for c in chores))
        else:
            chore_line = "<div class='notice'>No chores on the list yet — a grown-up can add them.</div>"
        last_html = render_entry(entries[0], kid_view=True, resubmit=False) if entries else "<div class='empty'>Nothing recorded yet.</div>"
        body = render_template(
            "home.html",
            kid_line=kid_line,
            chore_line=chore_line,
            pending=pending,
            approved=approved,
            rejected=rejected,
            earned=esc(fmt_money(earned)),
            last_html=last_html,
        )
        self.html_page("Home", body)

    def route_add_form(self, qs):
        adult = get_adult_from_request(self)
        kids = kids_detail()
        chores = chores_detail()
        default_kid = qs_get(qs, "kid")
        chore_options = "<option value=''>— pick a chore —</option>" + "".join(
            "<option value='" + esc(c["name"]) + "' data-value='" + esc(c["value"]) + "' data-description='" + esc(c["description"] or "") + "'>" + esc(c["name"]) + " (" + esc(fmt_money(c["value"])) + ")</option>" for c in chores)
        today = datetime.now().strftime("%Y-%m-%d")
        err = qs_get(qs, "err")
        enabled_slots = enabled_time_slots()
        slot_required = time_slot_required()
        slot_options = "<option value=''>— pick a time —</option>" + "".join(
            "<option value='" + t + "'>" + TIME_SLOT_ICONS[t] + " " + esc(TIME_SLOT_LABELS[t]) + "</option>"
            for t in enabled_slots)
        notice = ""
        if adult:
            notice = "<div class='notice'>You are signed in as a grown-up — chores are recorded by kids, not grown-ups. <a href='/adult'>Open approvals</a> instead.</div>"
        elif not get_setting_bool("allow_recording", True):
            notice = "<div class='notice'>Chore recording is turned off in settings. A grown-up can re-enable it under Grown-up sign in → Settings.</div>"
        elif not kids or not chores:
            notice = "<div class='notice'>No kids or chores on the list yet. A grown-up must add them first (Grown-up sign in → Manage kids / Chore list).</div>"
        avatar_btns = "".join(
            "<button type='button' class='avatar-btn' data-name='" + esc(k["name"]) + "' "
            "onclick='selectKid(this)' title='" + esc(k["name"]) + "'>"
            + avatar_html(k, 72)
            + "<span class='avatar-name'>" + esc(k["name"]) + "</span></button>"
            for k in kids)
        body = render_template(
            "add.html",
            default_kid=esc(default_kid),
            avatar_btns=avatar_btns,
            chore_options=chore_options,
            today=today,
            slot_label="required" if slot_required else "optional",
            slot_required_attr=" required" if slot_required else "",
            slot_options=slot_options,
            max_photo_mb=esc(max_photo_mb_str()),
            camera_zone=camera_zone('add', 'photo', auto_submit=False),
            error_html="<div class='warn'>" + esc(err) + "</div>" if err else "",
            notice_html=notice,
        )
        self.html_page("Record a chore", body, adult=adult)
    # -- routes: POST / add --
    # -- routes: POST / add --
    def route_add(self):
        adult = get_adult_from_request(self)
        if adult:
            self.redirect("/add?err=" + urllib.parse.quote("Grown-ups don't record chores."))
            return
        if not get_setting_bool("allow_recording", True):
            self.redirect("/add?err=" + urllib.parse.quote("Chore recording is turned off in settings."))
            return
        try:
            fields = parse_multipart(self)
        except Exception as e:
            self.redirect("/add?err=" + urllib.parse.quote(str(e)))
            return

        def text_field(name):
            v = fields.get(name)
            return v[2].strip() if v else ""

        kid = text_field("kid")
        chore = text_field("chore")
        chore_date = text_field("chore_date")
        time_slot = text_field("time_slot").strip().lower()
        description = text_field("description")[:1000]

        photo_data = None
        photo_ext = None
        photo_field = fields.get("photo")
        if photo_field and photo_field[0] == "file":
            fname, data = photo_field[1], photo_field[2]
            if data:
                if len(data) > max_photo_bytes():
                    self.redirect("/add?err=" + urllib.parse.quote("Photo is too large (max " + max_photo_mb_str() + ")."))
                    return
                ext = detect_image(fname, data)
                if ext is None:
                    self.redirect("/add?err=" + urllib.parse.quote("Photo must be a real JPG/PNG/GIF/WEBP image."))
                    return
                photo_data = data
                photo_ext = ext

        if not kid or not chore:
            self.redirect("/add?err=" + urllib.parse.quote("Please pick who did the chore and which chore it was."))
            return
        kid_row = get_kid(kid)
        if not kid_row:
            self.redirect("/add?err=" + urllib.parse.quote("That kid is not on the list. A grown-up must add them first."))
            return
        chore_row = get_chore(chore)
        if not chore_row:
            self.redirect("/add?err=" + urllib.parse.quote("That chore is not on the predefined list."))
            return
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", chore_date):
            chore_date = datetime.now().strftime("%Y-%m-%d")

        enabled = enabled_time_slots()
        if time_slot and time_slot not in enabled:
            time_slot = ""
        if time_slot_required() and not time_slot:
            self.redirect("/add?err=" + urllib.parse.quote("Pick a time of day (morning, afternoon or evening)."))
            return

        modifier = float(kid_row["modifier"] or 1.0)
        base = int(chore_row["value"] or 0)
        value = int(round(base * modifier))

        ts = now_iso()
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO chores (kid, chore, description, chore_date, time_slot, photo, status, value, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (kid, chore, description, chore_date, time_slot, "", "pending", value, ts, ts))
            new_id = cur.lastrowid

        if photo_data:
            fname_out = str(new_id) + "." + photo_ext
            (PHOTOS / fname_out).write_bytes(photo_data)
            with db() as conn:
                conn.execute("UPDATE chores SET photo = ? WHERE id = ?", (fname_out, new_id))

        self.redirect("/mine?name=" + urllib.parse.quote(kid))

    # -- routes: re-submitting rejected chores --
    def route_resubmit(self, entry_id):
        with db() as conn:
            row = conn.execute("SELECT id, kid, status, no_resubmit FROM chores WHERE id=?", (entry_id,)).fetchone()
        if not row:
            self.redirect("/mine?notice=" + urllib.parse.quote("That chore no longer exists."))
            return
        kid_qs = "name=" + urllib.parse.quote(row["kid"]) if row["kid"] else ""
        if row["status"] != "rejected":
            self.redirect("/mine?" + kid_qs + "&notice=" + urllib.parse.quote("Only rejected chores can be re-submitted."))
            return
        if row["no_resubmit"]:
            self.redirect("/mine?" + kid_qs + "&notice=" + urllib.parse.quote("Re-submit is blocked by a grown-up."))
            return
        if not get_setting_bool("allow_resubmit", True):
            self.redirect("/mine?" + kid_qs + "&notice=" + urllib.parse.quote("Re-submissions are turned off in settings."))
            return
        ts = now_iso()
        with db() as conn:
            conn.execute(
                "UPDATE chores SET status='pending', reason='', note='', no_resubmit=0, updated_at=? WHERE id=?",
                (ts, entry_id))
        self.redirect("/mine?" + kid_qs + "&notice=" + urllib.parse.quote("Chore re-submitted — a grown-up will review it again."))

    def route_no_resubmit(self, entry_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        blocked = 1 if field(form, "blocked") == "1" else 0
        ts = now_iso()
        with db() as conn:
            conn.execute("UPDATE chores SET no_resubmit=?, updated_at=? WHERE id=?", (blocked, ts, entry_id))
        msg = "Re-submit blocked for that submission." if blocked else "Re-submit allowed for that submission."
        self.redirect("/adult?status=rejected&notice=" + urllib.parse.quote(msg))

    # -- routes: week completion / payout --
    def route_week_complete(self, qs):
        adult = get_adult_from_request(self)
        if not adult:
            self.redirect("/adult"); return
        today = datetime.now().date()
        date_raw = qs_get(qs, "date")
        try:
            d = datetime.strptime(date_raw, "%Y-%m-%d").date() if date_raw else today
        except Exception:
            d = today
        start = week_start_date(d)
        end = start + timedelta(days=6)
        notice = qs_get(qs, "notice")
        delete_photos = get_setting_bool("week_complete_delete_photos", True)
        with db() as conn:
            rows = conn.execute(
                "SELECT id, photo, status FROM chores WHERE chore_date >= ? AND chore_date <= ?",
                (start.isoformat(), end.isoformat())).fetchall()
            photo_count = sum(1 for r in rows if r["photo"])
            pending = sum(1 for r in rows if r["status"] == "pending")
            approved = sum(1 for r in rows if r["status"] == "approved")
            rejected = sum(1 for r in rows if r["status"] == "rejected")
            completion = conn.execute("SELECT completed_at FROM week_completions WHERE week_start=?",
                                     (start.isoformat(),)).fetchone()
        notice_html = "<div class='notice'>" + esc(notice) + "</div>" if notice else ""
        waiting_html = ""
        if pending:
            waiting_html = (
                "<div class='warn small'>⏳ <b>" + str(pending) + " pending</b> entr"
                + ("y" if pending == 1 else "ies")
                + " in this week will NOT be approved by this action — review and approve or reject them first.</div>"
            )
        if completion:
            action_html = (
                "<div class='notice'>✅ This week is already marked complete "
                + ("(paid out " + esc(format_timestamp_full(completion["completed_at"])) + ")" if completion["completed_at"] else "")
                + ".</div>"
            )
        else:
            action_html = (
                "<div class='warn'>⚠️ Completing this week marks it paid out."
                + (" <b>" + str(photo_count) + " photo upload" + ("" if photo_count == 1 else "s") + "</b> will be removed to save storage — the chore entries themselves (and all other data) are kept, and kid avatar photos are never removed."
                   if delete_photos and photo_count else "")
                + "</div>"
                + waiting_html
                + "<form method='post' action='/adult/week-complete' class='inline' style='align-items:center'>"
                + "<input type='hidden' name='date' value='" + esc(d.isoformat()) + "'>"
                + "<button class='btn ok small' type='submit'>Mark week complete</button>"
                + "</form>"
            )
        body = (
            "<div class='card'><h2>Week complete</h2>"
            "<p class='small'>" + esc(week_label(start)) + "</p>"
            + "<p class='small' style='margin-top:0'>Starts " + esc(start.strftime("%A %d %b %Y")) + " (pocket money paid out this week).</p>"
            + notice_html
            + "<p style='margin-bottom:4px'><span class='tag'>" + str(len(rows)) + " entries</span> "
            + "<span class='tag'>" + str(approved) + " approved</span> "
            + "<span class='tag'>" + str(pending) + " pending</span> "
            + "<span class='tag'>" + str(rejected) + " rejected</span> "
            + "<span class='tag'>" + str(photo_count) + " photo upload" + ("" if photo_count == 1 else "s") + "</span></p>"
            + action_html
            + "<p style='margin-bottom:0;margin-top:12px'><a class='btn ghost small' href='/stats'>Back to stats</a></p></div>"
        )
        self.html_page("Week complete", body, adult=adult)

    def route_week_complete_post(self):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        date_raw = field(form, "date")
        try:
            d = datetime.strptime(date_raw, "%Y-%m-%d").date()
        except Exception:
            d = datetime.now().date()
        start = week_start_date(d)
        delete_photos = get_setting_bool("week_complete_delete_photos", True)
        auto, deleted_photos, already_done = complete_week(start, delete_photos)
        if already_done:
            self.redirect("/adult/week-complete?date=" + start.isoformat()
                          + "&notice=" + urllib.parse.quote("That week is already marked complete."))
            return
        backup_name = create_backup()
        notice = "Week marked complete"
        if delete_photos and deleted_photos:
            notice += " — removed " + str(len(deleted_photos)) + " photo upload" + ("" if len(deleted_photos) == 1 else "s")
        notice += "."
        if auto:
            notice += " Also marked complete: " + ", ".join(week_label(ws) for ws in auto)                       + " (their photo uploads were kept)."
        if backup_name:
            notice += " Backup saved: " + backup_name + "."
        self.redirect("/adult/week-complete?date=" + start.isoformat()
                      + "&notice=" + urllib.parse.quote(notice))

    def route_weeks(self, qs):
        adult = get_adult_from_request(self)
        if not adult:
            self.redirect("/adult"); return
        notice = qs_get(qs, "notice")
        err = qs_get(qs, "err")
        with db() as conn:
            rows = conn.execute("SELECT chore_date, status, value FROM chores").fetchall()
            completions = {r["week_start"]: r["completed_at"] for r in
                           conn.execute("SELECT week_start, completed_at FROM week_completions")}
        weeks = {}
        for r in rows:
            try:
                d = datetime.strptime(r["chore_date"], "%Y-%m-%d").date()
            except Exception:
                continue
            ws = week_start_date(d)
            w = weeks.setdefault(ws.isoformat(), {
                "start": ws, "entries": 0, "approved": 0, "pending": 0,
                "rejected": 0, "paid": 0,
            })
            w["entries"] += 1
            if r["status"] == "approved":
                w["approved"] += 1
                w["paid"] += int(r["value"] or 0)
            elif r["status"] == "pending":
                w["pending"] += 1
            else:
                w["rejected"] += 1
        # include completed weeks that have no entries at all
        for ws_iso, completed_at in completions.items():
            if ws_iso not in weeks:
                try:
                    ws = datetime.strptime(ws_iso, "%Y-%m-%d").date()
                except Exception:
                    continue
                weeks[ws_iso] = {"start": ws, "entries": 0, "approved": 0,
                                 "pending": 0, "rejected": 0, "paid": 0}
        weeks_list = sorted(weeks.values(), key=lambda w: w["start"], reverse=True)
        today = datetime.now().date()
        current_start = week_start_date(today)

        rows_html = []
        for w in weeks_list:
            key = w["start"].isoformat()
            completed_at = completions.get(key)
            is_current = w["start"] == current_start
            if completed_at:
                badge = ("<span class='week-badge done'>✅ Complete</span> "
                         "<span class='small'>paid out " + esc(format_timestamp_full(completed_at)) + "</span>")
                action = ""
            else:
                badge = "<span class='tag'>⏳ Not paid out</span>"
                action = (
                    "<form method='post' action='/adult/weeks/complete' class='inline' style='margin:0'>"
                    "<input type='hidden' name='date' value='" + esc(key) + "'>"
                    "<button class='btn ok small' type='submit'>Mark complete</button></form>"
                )
            current_tag = " <span class='small'>(current week)</span>" if is_current else ""
            rows_html.append(
                "<div class='card week-row'>"
                "<div class='week-row-head'>"
                "<div><b>" + esc(week_label(w["start"])) + "</b>" + current_tag + "</div>"
                + badge
                + "</div>"
                "<div class='week-row-meta'>"
                "<span class='tag'>" + str(w["entries"]) + " entr" + ("y" if w["entries"] == 1 else "ies") + "</span> "
                "<span class='tag'>" + str(w["approved"]) + " approved</span> "
                "<span class='tag'>" + str(w["pending"]) + " pending</span> "
                "<span class='tag'>" + str(w["rejected"]) + " rejected</span>"
                "</div>"
                "<div class='week-row-paid'>Paid out: <b>" + esc(fmt_money(w["paid"])) + "</b></div>"
                + action
                + "</div>"
            )
        if not rows_html:
            rows_html = ["<div class='card empty'>No weeks with chores yet.</div>"]
        notice_html = "<div class='notice'>" + esc(notice) + "</div>" if notice else ""
        err_html = "<div class='warn'>" + esc(err) + "</div>" if err else ""
        body = (
            "<div class='card'><h2>Weeks</h2>"
            "<p class='small' style='margin-top:0'>Pocket money is paid out weekly. Each row shows the week’s "
            "payout (approved value) and whether it has been marked complete. Completing a week also completes "
            "any earlier weeks that were never paid out — their photo uploads are kept, only the target week’s "
            "photos are removed (if that setting is on).</p>"
            + notice_html + err_html
            + "</div>"
            + "".join(rows_html)
            + "<p style='margin-top:14px'><a class='btn ghost small' href='/adult'>Back to approvals</a></p>"
        )
        self.html_page("Weeks", body, adult=adult)

    def route_weeks_complete_post(self):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        date_raw = field(form, "date")
        try:
            d = datetime.strptime(date_raw, "%Y-%m-%d").date()
        except Exception:
            self.redirect("/adult/weeks?err=" + urllib.parse.quote("Invalid week date.")); return
        start = week_start_date(d)
        delete_photos = get_setting_bool("week_complete_delete_photos", True)
        auto, deleted_photos, already_done = complete_week(start, delete_photos)
        if already_done:
            self.redirect("/adult/weeks?err=" + urllib.parse.quote("That week is already marked complete.")); return
        create_backup()
        notice = "Week marked complete"
        if delete_photos and deleted_photos:
            notice += " — removed " + str(len(deleted_photos)) + " photo upload" + ("" if len(deleted_photos) == 1 else "s")
        notice += "."
        if auto:
            notice += " Also marked complete: " + ", ".join(week_label(ws) for ws in auto)                       + " (their photo uploads were kept)."
        self.redirect("/adult/weeks?notice=" + urllib.parse.quote(notice))

    def route_backups(self, qs):
        adult = get_adult_from_request(self)
        if not adult:
            self.redirect("/adult"); return
        notice = qs_get(qs, "notice")
        err = qs_get(qs, "err")
        backups = list_backups()
        rows_html = []
        for b in backups:
            ts = datetime.fromtimestamp(b["mtime"]).strftime("%Y-%m-%d %H:%M:%S")
            size_kb = (b["size"] + 1023) // 1024
            rows_html.append(
                "<tr><td>" + esc(b["name"]) + "</td><td>" + esc(ts) + "</td>"
                "<td>" + str(size_kb) + " KB</td>"
                "<td><a class='btn ghost small' href='/adult/backups/download/" + esc(b["name"]) + "'>Download</a></td></tr>"
            )
        notice_html = "<div class='notice'>" + esc(notice) + "</div>" if notice else ""
        err_html = "<div class='warn'>" + esc(err) + "</div>" if err else ""
        if rows_html:
            table = ("<table class='table'><thead><tr><th>Backup</th><th>Created</th><th>Size</th><th></th></tr></thead>"
                     "<tbody>" + "".join(rows_html) + "</tbody></table>")
        else:
            table = "<div class='card empty'>No backups yet — create one below.</div>"
        body = (
            "<div class='card'><h2>Backups</h2>"
            "<p class='small' style='margin-top:0'>A backup is saved automatically each time a week is marked complete. "
            "You can also create one manually at any time. Backups are plain SQLite database files stored next to the database.</p>"
            + notice_html + err_html
            + "<form method='post' action='/adult/backups/create' class='inline' style='margin:10px 0'>"
            "<button class='btn' type='submit'>Create backup now</button></form>"
            + table + "</div>"
            "<p style='margin-top:14px'><a class='btn ghost small' href='/adult'>Back to approvals</a></p>"
        )
        self.html_page("Backups", body, adult=adult)

    def route_backup_create(self):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        name = create_backup()
        if name:
            self.redirect("/adult/backups?notice=" + urllib.parse.quote("Backup saved: " + name))
        else:
            self.redirect("/adult/backups?err=" + urllib.parse.quote("Backup failed — check the backups directory is writable."))

    def route_backup_download(self, name):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        bd = backup_dir()
        path = bd / name
        try:
            resolved = path.resolve()
            if resolved.parent != bd.resolve() or not resolved.name.startswith("pocket-money-backup-"):
                raise ValueError("bad name")
        except Exception:
            self.html_page("Not found", "<div class='card empty'>No such backup.</div>", 404); return
        if not resolved.exists():
            self.html_page("Not found", "<div class='card empty'>No such backup.</div>", 404); return
        self._send(200, resolved.read_bytes(), "application/octet-stream", [
            ("Content-Disposition", "attachment; filename=\"" + resolved.name + "\""),
        ])

    def route_mine(self, qs):
        name = qs_get(qs, "name")
        kids = kids_detail()
        if not name and kids:
            name = kids[0]["name"]
        picker = ""
        if kids:
            avatar_links = "".join(
                "<a class='avatar-link' href='/mine?name=" + urllib.parse.quote(k["name"]) + "' title='" + esc(k["name"]) + "'>"
                + avatar_html(k, 72)
                + "<span class='avatar-name'>" + esc(k["name"]) + "</span></a>"
                for k in kids)
            picker = "<div class='avatar-row'>" + avatar_links + "</div>"
        entries = get_entries(kid=name) if name else []
        notice = qs_get(qs, "notice")
        notice_html = "<div class='notice'>" + esc(notice) + "</div>" if notice else ""
        if not name:
            section = "<div class='card empty'>Pick your name above to see your chores.</div>"
        elif not entries:
            section = "<div class='card empty'>" + esc(name) + " — nothing recorded yet. <a href='/add?kid=" + urllib.parse.quote(name) + "'>Record one</a>.</div>"
        else:
            earned = sum(int(e["value"] or 0) for e in entries if e["status"] == "approved")
            groups = group_entries_by_week(entries)
            weeks_expanded_default = get_setting_bool("weeks_default_expanded", False)
            # approved values per week, oldest -> newest for the average comparison
            week_approved = [sum(int(e["value"] or 0) for e in g["entries"] if e["status"] == "approved") for g in groups]
            week_sections = []
            for i, group in enumerate(groups):
                week_entries = group["entries"]
                w_earned = week_approved[i]
                completed_at = week_completed_at(group["start"])
                done_badge = (
                    "<span class='week-badge done'>✅ Week complete</span>"
                    + (" <span class='week-stats'>paid out " + esc(format_timestamp_full(completed_at)) + "</span>" if completed_at else "")
                    if completed_at else ""
                )
                # compare with the average of the weeks prior (older)
                older = week_approved[i + 1:] if i + 1 < len(week_approved) else []
                if older:
                    avg = sum(older) / len(older)
                    if avg > 0:
                        diff = (w_earned - avg) / avg * 100.0
                        if abs(diff) < 1.0:
                            delta_html = "<span class='week-delta flat' title='Average of prior weeks: " + esc(fmt_money(int(avg))) + "'>≈ avg</span>"
                        elif diff > 0:
                            delta_html = "<span class='week-delta up' title='Average of prior weeks: " + esc(fmt_money(int(avg))) + "'>▲ " + "{:.0f}%".format(diff) + " vs avg</span>"
                        else:
                            delta_html = "<span class='week-delta down' title='Average of prior weeks: " + esc(fmt_money(int(avg))) + "'>▼ " + "{:.0f}%".format(abs(diff)) + " vs avg</span>"
                    else:
                        delta_html = "<span class='week-delta flat'>—</span>"
                else:
                    delta_html = "<span class='week-delta flat' title='No earlier weeks to compare with'>first week</span>"
                open_attr = " open" if weeks_expanded_default else ""
                week_sections.append(
                    "<details class='week-group'" + open_attr + ">"
                    "<summary>"
                    "<span>📅 " + esc(week_label(group["start"])) + "</span>"
                    "<span class='week-stats'>" + str(len(week_entries)) + " entr" + ("y" if len(week_entries) == 1 else "ies")
                    + " · approved " + esc(fmt_money(w_earned)) + "</span>"
                    + delta_html
                    + done_badge
                    + "</summary>"
                    "<div class='week-body'>"
                    + "".join(render_entry(e, kid_view=True) for e in week_entries)
                    + "</div></details>"
                )
            section = (
                "<h3 class='section'>" + esc(name) + "’s chores (" + str(len(entries)) + ")</h3>"
                "<p class='small'>Approved value: " + esc(fmt_money(earned)) + "</p>"
                + "".join(week_sections)
            )
        body = render_template(
            "mine.html",
            picker=picker,
            notice_html=notice_html,
            section=section,
        )
        self.html_page("My chores", body)

    def route_stats(self, qs):
        adult = get_adult_from_request(self)
        settings = get_settings()
        kids = kids_detail()
        default_period = settings.get("default_stats_period") or "this_week"
        if default_period not in dict(STAT_PERIODS):
            default_period = "this_week"
        period = qs_get(qs, "period", default_period)
        start_raw = qs_get(qs, "start")
        end_raw = qs_get(qs, "end")
        err = ""
        if period not in dict(STAT_PERIODS):
            period = default_period
        note = ""
        if period == "custom":
            start_date, end_date = stat_period_range("custom", start_raw, end_raw)
            if start_date is None or end_date is None:
                period = default_period if default_period != "custom" else "this_week"
                start_date, end_date = stat_period_range(period, "", "")
                note = "Custom range was invalid — showing " + dict(STAT_PERIODS).get(period, "Last 30 days") + "."
        else:
            start_date, end_date = stat_period_range(period, "", "")

        selected_kids = [n.strip() for n in qs_get(qs, "kids").split(",") if n.strip()]
        valid_names = {k["name"] for k in kids}
        selected_kids = [n for n in selected_kids if n in valid_names]

        q = "SELECT * FROM chores"
        conds, args = [], []
        if start_date:
            conds.append("chore_date >= ?"); args.append(start_date.isoformat())
        if end_date:
            conds.append("chore_date <= ?"); args.append(end_date.isoformat())
        if selected_kids:
            marks = ",".join("?" for _ in selected_kids)
            conds.append("kid IN (" + marks + ")"); args.extend(selected_kids)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY chore_date ASC"
        with db() as conn:
            entries = conn.execute(q, args).fetchall()

        approved = [entry for entry in entries if entry["status"] == "approved"]
        pending = [entry for entry in entries if entry["status"] == "pending"]
        rejected = [entry for entry in entries if entry["status"] == "rejected"]
        approved_sum = sum(int(entry["value"] or 0) for entry in approved)
        pending_sum = sum(int(entry["value"] or 0) for entry in pending)

        # preferred chore (by approved value, then count)
        chore_map = {}
        for entry in approved:
            key = entry["chore"]
            if key not in chore_map:
                chore_map[key] = [0, 0]
            chore_map[key][0] += int(entry["value"] or 0)
            chore_map[key][1] += 1
        preferred = None
        if chore_map:
            preferred = max(chore_map.items(), key=lambda kv: (kv[1][0], kv[1][1]))

        chore_values = {name: vals[0] for name, vals in chore_map.items()}
        chore_colors = chore_color_map(chore_values)

        # per-kid approved values (grown-ups see all kids)
        kid_map = {}
        for entry in approved:
            kid_map[entry["kid"]] = kid_map.get(entry["kid"], 0) + int(entry["value"] or 0)

        # per-chore approved values for bars
        chore_items = sorted(((name, vals[0]) for name, vals in chore_map.items()), key=lambda it: -it[1])[:8]

        # per-day bars (<=45 days) else per-month, stacked by chore type
        day_span = None
        if start_date and end_date:
            day_span = (end_date - start_date).days + 1

        def stacked_buckets(bucket_of):
            buckets = {}
            for entry in approved:
                key = bucket_of(entry)
                buckets.setdefault(key, {})
                v = int(entry["value"] or 0)
                buckets[key][entry["chore"]] = buckets[key].get(entry["chore"], 0) + v
            items = []
            for key, chore_vals in buckets.items():
                segs = sorted(chore_vals.items(), key=lambda kv: -kv[1])
                items.append({
                    "key": key,
                    "segments": segs,
                    "total": sum(v for _, v in segs),
                })
            return items

        if day_span is None or day_span <= 45:
            bucket_of = lambda e: e["chore_date"]
            raw = stacked_buckets(bucket_of)
            if start_date and end_date:
                d = start_date
                items = []
                raw_by_key = {r["key"]: r for r in raw}
                while d <= end_date:
                    key = d.isoformat()
                    r = raw_by_key.get(key)
                    items.append({"label": d.strftime("%d %b"),
                                  "segments": r["segments"] if r else [],
                                  "total": r["total"] if r else 0})
                    d += timedelta(days=1)
            else:
                def key_sort(k):
                    return k
                items = [{"label": k, "segments": r["segments"], "total": r["total"]}
                         for r in sorted(raw, key=lambda r: r["key"]) for k in [r["key"]]]
            chart_title = "Earnings per day"
        else:
            bucket_of = lambda e: e["chore_date"][:7]
            raw = stacked_buckets(bucket_of)
            items = [{"label": r["key"], "segments": r["segments"], "total": r["total"]}
                     for r in sorted(raw, key=lambda r: r["key"])]
            chart_title = "Earnings per month"

        # status donut (counts)
        donut_segments = [
            ("Approved", len(approved), "#16a34a"),
            ("Pending", len(pending), "#d97706"),
            ("Rejected", len(rejected), "#dc2626"),
        ]

        # --- build the filter form ---
        period_options = "".join(
            "<option value='" + key + "' " + ("selected" if key == period else "") + ">" + esc(label) + "</option>"
            for key, label in STAT_PERIODS)
        date_inputs = (
            "<div id='custom-dates' style='display:" + ("contents" if period == "custom" else "none") + "'>"
            "<label>From<br><input type='date' name='start' value='" + esc(start_raw) + "'></label>"
            "<label>To<br><input type='date' name='end' value='" + esc(end_raw) + "'></label>"
            "</div>"
        )
        kids_qs = "kids=" + urllib.parse.quote(",".join(selected_kids)) if selected_kids else ""
        export_qs = []
        if period: export_qs.append("period=" + urllib.parse.quote(period))
        if period == "custom":
            export_qs.append("start=" + urllib.parse.quote(start_raw))
            export_qs.append("end=" + urllib.parse.quote(end_raw))
        if selected_kids:
            export_qs.append("kids=" + urllib.parse.quote(",".join(selected_kids)))
        export_link = "/stats/export?" + "&".join(export_qs)
        export_btn = (
            "<a class='btn ghost' href='" + export_link + "' title='Download the current selection as CSV'>⬇ Export CSV</a>"
        )
        filter_form = (
            "<form method='get' action='/stats' class='filter-form'>"
            "<input type='hidden' name='kids' value='" + esc(",".join(selected_kids)) + "'>"
            "<label>Period<br><select name='period' id='period-select' onchange='toggleCustom()'>" + period_options + "</select></label>"
            + date_inputs
            + "<button class='btn' type='submit'>Apply</button>" + export_btn +
            "</form>"
        )
        # range text
        if start_date and end_date:
            range_text = esc(start_date.strftime("%d %b %Y")) + " – " + esc(end_date.strftime("%d %b %Y"))
        else:
            range_text = "All time"

        # --- avatar picker: click a kid to toggle them in/out of the stats ---
        avatar_btns = ""
        for k in kids:
            sel = k["name"] in selected_kids
            avatar_btns += (
                "<button type='button' class='avatar-btn kid-toggle" + (" selected" if sel else "") + "' onclick='toggleKid(this)' data-name='" + esc(k["name"]) + "' title='Toggle " + esc(k["name"]) + "'>"
                + avatar_html(k, 72)
                + "<span class='avatar-name'>" + esc(k["name"]) + "</span></button>"
            )
        picker = (
            "<div class='avatar-row'>" + avatar_btns + "</div>"
            "<p class='small'>Click a kid to toggle them in or out of the stats — select several to combine them. "
            + ("<b>Nothing selected: showing all kids.</b>" if not selected_kids else "<b>Selected: " + esc(", ".join(selected_kids)) + "</b>")
            + "</p>"
        ) if avatar_btns else ""
        picker += (
            "<script>function toggleKid(btn){"
            "  var params = new URLSearchParams(window.location.search);"
            "  var name = btn.getAttribute('data-name');"
            "  var kids = (params.get('kids')||'').split(',').filter(function(n){return n;});"
            "  var i = kids.indexOf(name);"
            "  if (i === -1) kids.push(name); else kids.splice(i, 1);"
            "  if (kids.length) params.set('kids', kids.join(',')); else params.delete('kids');"
            "  window.location.search = params.toString();"
            "}</script>"
        ) if avatar_btns else ""

        # --- cards ---
        if selected_kids:
            scope_label = ", ".join(selected_kids)
        else:
            scope_label = "All kids"
        cards = (
            "<div class='stat-cards'>"
            "<div class='stat-card'><div class='stat-num'>" + esc(fmt_money(approved_sum)) + "</div><div class='stat-label'>Approved</div></div>"
            "<div class='stat-card'><div class='stat-num'>" + esc(fmt_money(pending_sum)) + "</div><div class='stat-label'>Pending (" + str(len(pending)) + ")</div></div>"
            "<div class='stat-card'><div class='stat-num'>" + str(len(entries)) + "</div><div class='stat-label'>Entries</div></div>"
            "<div class='stat-card'><div class='stat-num'>" + (esc(preferred[0]) if preferred else "—") + "</div><div class='stat-label'>Preferred chore</div></div>"
            "</div>"
        )

        # --- week payout card (grown-ups) ---
        week_card_section = ""
        if adult:
            today_d = datetime.now().date()
            wk_start = week_start_date(today_d)
            wk_completion = week_completed_at(wk_start)
            if wk_completion:
                week_status_line = (
                    "<p class='small' style='margin:4px 0 0'>✅ " + esc(week_label(wk_start))
                    + " is already marked complete</p>"
                )
            else:
                week_status_line = (
                    "<p class='small' style='margin:4px 0 0'>⏳ " + esc(week_label(wk_start)) + " is not marked complete yet.</p>"
                )
            week_card_section = (
                "<div class='card'><h3 class='section' style='margin-top:0'>Week payout</h3>"
                "<p class='small' style='margin-top:0'>Pocket money is paid out weekly. Review the current week and mark it complete to clear its photo uploads.</p>"
                + week_status_line
                + "<p style='margin-bottom:0'><a class='btn ghost' href='/adult/week-complete?date=" + today_d.isoformat() + "'>Review this week</a></p></div>"
            )

        # --- kid bars (grown-ups, all-kids scope) ---
        kid_bars_section = ""
        if adult and not selected_kids:
            kid_bars_section = (
                "<div class='card'><h3 class='section'>By kid — approved</h3>"
                + chart_bars(sorted(kid_map.items(), key=lambda kv: -kv[1]), fmt=fmt_money)
                + "</div>"
            )

        # --- chore-type pie (all kids scope) ---
        pie_section = (
            "<div class='card'><h3 class='section'>By chore type — approved</h3>"
            + pie([(name, chore_values[name], chore_colors[name]) for name in chore_values], fmt=fmt_money)
            + "</div>"
        )

        # --- chore bars (matching colours) ---
        chore_section = (
            "<div class='card'><h3 class='section'>By chore — approved</h3>"
            + chart_bars(chore_items, colors=chore_colors, fmt=fmt_money)
            + "</div>"
        )

        # --- day chart (stacked by chore type, matching colours) ---
        day_section = (
            "<div class='card'><h3 class='section'>" + esc(chart_title) + "</h3>"
            + day_chart(items, colors=chore_colors, fmt=fmt_money)
            + "</div>"
        )

        # --- donut ---
        donut_section = (
            "<div class='card'><h3 class='section'>Status breakdown</h3>"
            + donut(donut_segments)
            + "</div>"
        )

        # pie + status donut side by side
        charts_pair = (
            "<div class='charts-pair'>"
            + pie_section
            + donut_section
            + "</div>"
        )

        err_html = "<div class='warn'>" + esc(note) + "</div>" if note else ""

        body = render_template(
            "stats.html",
            scope_label=esc(scope_label),
            range_text=range_text,
            picker=picker,
            filter_form=filter_form,
            error_html=err_html,
            cards=cards,
            week_card_section=week_card_section,
            kid_bars_section=kid_bars_section,
            charts_pair=charts_pair,
            chore_section=chore_section,
            day_section=day_section,
        )
        self.html_page("Stats", body, adult=adult)

    def route_stats_export(self, qs):
        """Download the currently filtered stats as a CSV file."""
        kid_raw = qs_get(qs, "kids")
        kids = [n.strip() for n in kid_raw.split(",") if n.strip()]
        settings = get_settings()
        default_period = settings.get("default_stats_period") or "this_week"
        if default_period not in dict(STAT_PERIODS):
            default_period = "this_week"
        period = qs_get(qs, "period", default_period)
        start_raw = qs_get(qs, "start")
        end_raw = qs_get(qs, "end")
        if period not in dict(STAT_PERIODS):
            period = default_period
        if period == "custom":
            start_date, end_date = stat_period_range("custom", start_raw, end_raw)
            if start_date is None or end_date is None:
                period = default_period if default_period != "custom" else "this_week"
                start_date, end_date = stat_period_range(period, "", "")
        else:
            start_date, end_date = stat_period_range(period, "", "")

        q = "SELECT * FROM chores"
        conds, args = [], []
        if start_date:
            conds.append("chore_date >= ?"); args.append(start_date.isoformat())
        if end_date:
            conds.append("chore_date <= ?"); args.append(end_date.isoformat())
        if kids:
            marks = ",".join("?" for _ in kids)
            conds.append("kid IN (" + marks + ")"); args.extend(kids)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY chore_date ASC, created_at ASC"
        with db() as conn:
            entries = conn.execute(q, args).fetchall()

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["kid", "chore", "date", "time_slot", "status", "value", "reason", "note", "description", "created_at", "updated_at"])
        for e in entries:
            slot = (e["time_slot"] or "").strip().lower()
            slot_label = TIME_SLOT_LABELS.get(slot, slot)
            writer.writerow([
                e["kid"], e["chore"], e["chore_date"], slot_label,
                e["status"], fmt_money(int(e["value"] or 0)),
                e["reason"] or "", e["note"] or "", e["description"] or "",
                e["created_at"] or "", e["updated_at"] or "",
            ])
        buf.write("")
        body = buf.getvalue()
        scope = "all-kids" if not kids else ",".join(kids)
        scope = re.sub(r"[^\w\-.]+", "-", scope)[:80]
        fname = "pocket-money-stats-" + period + "-" + scope + ".csv"
        self._send(200, body, "text/csv; charset=utf-8", [
            ("Content-Disposition", "attachment; filename=\"" + fname + "\""),
        ])

    # -- routes: grown-up sign-in & approval --
    def route_adult(self, qs):
        adult = get_adult_from_request(self)
        if not adult:
            err = qs_get(qs, "err")
            err_html = "<div class='warn'>" + esc(err) + "</div>" if err else ""
            adults = get_adults()
            if not adults:
                body = render_template("adult_setup.html", error_html=err_html)
                self.html_page("Grown-up setup", body)
                return
            adult_options = "".join(
                "<option value='" + esc(a["name"]) + "'>" + esc(a["name"]) + "</option>"
                for a in adults)
            body = render_template("adult_login.html", error_html=err_html, adult_options=adult_options)
            self.html_page("Grown-up sign in", body)
            return

        status_filter = qs_get(qs, "status", "pending")
        if status_filter not in ("pending", "approved", "rejected", "all"):
            status_filter = "pending"
        err = qs_get(qs, "err")
        notice = qs_get(qs, "notice")
        all_entries = get_entries()
        pending = sum(1 for e in all_entries if e["status"] == "pending")
        approved = sum(1 for e in all_entries if e["status"] == "approved")
        rejected = sum(1 for e in all_entries if e["status"] == "rejected")
        if status_filter == "all":
            entries = all_entries
        else:
            entries = [e for e in all_entries if e["status"] == status_filter]

        def tab(key, label, count):
            return "<a class='" + ("active" if status_filter == key else "") + "' href='/adult?status=" + key + "'>" + label + " (" + str(count) + ")</a>"

        tabs_html = (tab("pending", "Pending", pending)
                     + tab("approved", "Approved", approved)
                     + tab("rejected", "Rejected", rejected)
                     + tab("all", "All", len(all_entries)))

        err_html = "<div class='warn'>" + esc(err) + "</div>" if err else ""
        notice_html = "<div class='notice'>" + esc(notice) + "</div>" if notice else ""
        show_del = status_filter != "pending"
        entries_html = "".join(
            render_entry(e, show_actions=(e["status"] == "pending"), show_delete=show_del,
                         show_block_form=(e["status"] == "rejected")) for e in entries)
        if not entries_html:
            entries_html = "<div class='card empty'>Nothing here.</div>"

        body = render_template(
            "approvals.html",
            pending=pending,
            approved=approved,
            rejected=rejected,
            adult_name=esc(adult["name"]),
            tabs=tabs_html,
            error_html=err_html,
            notice_html=notice_html,
            entries_html=entries_html,
        )
        self.html_page("Approve chores", body, adult=adult)

    def route_adult_setup(self):
        form = parse_form(self)
        name = field(form, "name")[:40]
        pin = field(form, "pin")
        pin2 = field(form, "pin2")
        if len(get_adults()) > 0:
            self.redirect("/adult"); return
        if not name:
            self.redirect("/adult?err=" + urllib.parse.quote("Enter a grown-up name.")); return
        if len(pin) < 4:
            self.redirect("/adult?err=" + urllib.parse.quote("PIN must be at least 4 characters.")); return
        if pin != pin2:
            self.redirect("/adult?err=" + urllib.parse.quote("PINs don't match.")); return
        token = secrets.token_hex(32)
        with db() as conn:
            conn.execute("INSERT INTO adults (name, pin_hash, session_token) VALUES (?,?,?)", (name, pin_hash(pin), token))
        self._login_redirect(name, token)

    def route_adult_login(self):
        form = parse_form(self)
        name = field(form, "name")
        pin = field(form, "pin")
        adult = get_adult_with_hash(name)
        if adult and pin and verify_pin(pin, name, adult["pin_hash"]):
            token = secrets.token_hex(32)
            with db() as conn:
                conn.execute("UPDATE adults SET session_token=? WHERE id=?", (token, adult["id"]))
            self._login_redirect(name, token)
            return
        self.redirect("/adult?err=" + urllib.parse.quote("Wrong name or PIN."))

    def _login_redirect(self, name, token):
        self.redirect("/adult", 303, [("Set-Cookie",
            "adult_auth=" + urllib.parse.quote(name) + ":" + token + "; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000")])

    def route_approve(self, entry_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        note = field(form, "note")[:300]
        ts = now_iso()
        with db() as conn:
            conn.execute("UPDATE chores SET status='approved', note=?, reason='', updated_at=? WHERE id=? AND status='pending'",
                         (note, ts, entry_id))
        self.redirect("/adult?status=pending")

    def route_reject(self, entry_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        reason = field(form, "reason")[:400]
        if not reason:
            self.redirect("/adult?status=pending&err=" + urllib.parse.quote("Rejection requires a reason."))
            return
        ts = now_iso()
        with db() as conn:
            conn.execute("UPDATE chores SET status='rejected', reason=?, note='', updated_at=? WHERE id=? AND status='pending'",
                         (reason, ts, entry_id))
        self.redirect("/adult?status=pending")

    def route_delete_entry(self, entry_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        with db() as conn:
            row = conn.execute("SELECT photo FROM chores WHERE id=?", (entry_id,)).fetchone()
            conn.execute("DELETE FROM chores WHERE id=?", (entry_id,))
        if row and row["photo"]:
            try:
                (PHOTOS / row["photo"]).unlink(missing_ok=True)
            except Exception:
                pass
        self.redirect("/adult?status=all")
    # -- routes: edit chores / kids / grown-ups (grown-up) --
    def route_edit_chore_get(self, chore_id):
        adult = get_adult_from_request(self)
        if not adult:
            self.redirect("/adult"); return
        with db() as conn:
            c = conn.execute("SELECT * FROM chore_list WHERE id=?", (chore_id,)).fetchone()
        if not c:
            self.redirect("/adult/chores?err=" + urllib.parse.quote("That chore no longer exists.")); return
        try:
            dec = int(get_setting("currency_decimals", "2") or 2)
        except Exception:
            dec = 2
        divisor = 10 ** dec
        body = render_template(
            "edit_chore.html",
            chore_id=chore_id,
            chore_name=esc(c["name"]),
            chore_value=f"{int(c['value'] or 0) / divisor:.{dec}f}",
            chore_description=esc(c["description"] or ""),
            error_html=err_html_for(self),
        )
        self.html_page("Edit chore", body, adult=adult)

    def route_edit_chore(self, chore_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        name = field(form, "name")[:60]
        description = field(form, "description")[:200]
        raw = field(form, "value")
        try:
            dec = int(get_setting("currency_decimals", "2") or 2)
        except Exception:
            dec = 2
        minor = parse_chore_value(raw, dec)
        if minor is not None and minor < 0:
            minor = None
        if not name or minor is None:
            self.redirect("/adult/chores/edit/" + str(chore_id) + "?err=" + urllib.parse.quote("Enter a name and a valid value.")); return
        with db() as conn:
            c = conn.execute("SELECT * FROM chore_list WHERE id=?", (chore_id,)).fetchone()
            if not c:
                self.redirect("/adult/chores?err=" + urllib.parse.quote("That chore no longer exists.")); return
            old_name = c["name"]
            try:
                conn.execute("UPDATE chore_list SET name=?, value=?, description=? WHERE id=?", (name, minor, description, chore_id))
            except Exception:
                self.redirect("/adult/chores/edit/" + str(chore_id) + "?err=" + urllib.parse.quote("A chore with that name already exists.")); return
            if old_name != name:
                # keep recorded entries consistent with the renamed chore
                conn.execute("UPDATE chores SET chore=? WHERE chore=?", (name, old_name))
        self.redirect("/adult/chores")

    def route_edit_kid_get(self, kid_id):
        adult = get_adult_from_request(self)
        if not adult:
            self.redirect("/adult"); return
        with db() as conn:
            k = conn.execute("SELECT * FROM kid_list WHERE id=?", (kid_id,)).fetchone()
        if not k:
            self.redirect("/adult/kids?err=" + urllib.parse.quote("That kid no longer exists.")); return
        body = render_template(
            "edit_kid.html",
            kid_id=kid_id,
            kid_name=esc(k["name"]),
            kid_modifier=esc(str(k["modifier"])),
            error_html=err_html_for(self),
        )
        self.html_page("Edit kid", body, adult=adult)

    def route_edit_kid(self, kid_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        name = field(form, "name")[:40]
        raw = field(form, "modifier")
        try:
            mod = float(raw) if raw else 1.0
            if mod < 0 or mod > 5:
                raise ValueError
        except Exception:
            mod = None
        if not name:
            self.redirect("/adult/kids/edit/" + str(kid_id) + "?err=" + urllib.parse.quote("Enter a valid name.")); return
        if mod is None:
            self.redirect("/adult/kids/edit/" + str(kid_id) + "?err=" + urllib.parse.quote("Enter a valid modifier (0–5).")); return
        with db() as conn:
            k = conn.execute("SELECT * FROM kid_list WHERE id=?", (kid_id,)).fetchone()
            if not k:
                self.redirect("/adult/kids?err=" + urllib.parse.quote("That kid no longer exists.")); return
            old_name = k["name"]
            try:
                conn.execute("UPDATE kid_list SET name=?, modifier=? WHERE id=?", (name, mod, kid_id))
            except Exception:
                self.redirect("/adult/kids/edit/" + str(kid_id) + "?err=" + urllib.parse.quote("A kid with that name already exists.")); return
            if old_name != name:
                # keep recorded entries and suggestions consistent with the renamed kid
                conn.execute("UPDATE chores SET kid=? WHERE kid=?", (name, old_name))
                conn.execute("UPDATE chore_suggestions SET kid=? WHERE kid=?", (name, old_name))
        self.redirect("/adult/kids")

    def route_edit_adult_get(self, adult_id):
        adult = get_adult_from_request(self)
        if not adult:
            self.redirect("/adult"); return
        with db() as conn:
            a = conn.execute("SELECT * FROM adults WHERE id=?", (adult_id,)).fetchone()
        if not a:
            self.redirect("/adult/adults?err=" + urllib.parse.quote("That grown-up no longer exists.")); return
        body = render_template(
            "edit_adult.html",
            adult_id=adult_id,
            adult_name=esc(a["name"]),
            error_html=err_html_for(self),
        )
        self.html_page("Edit grown-up", body, adult=adult)

    def route_edit_adult(self, adult_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        name = field(form, "name")[:40]
        if not name:
            self.redirect("/adult/adults/edit/" + str(adult_id) + "?err=" + urllib.parse.quote("Enter a name.")); return
        with db() as conn:
            a = conn.execute("SELECT * FROM adults WHERE id=?", (adult_id,)).fetchone()
            if not a:
                self.redirect("/adult/adults?err=" + urllib.parse.quote("That grown-up no longer exists.")); return
            try:
                conn.execute("UPDATE adults SET name=? WHERE id=?", (name, adult_id))
            except Exception:
                self.redirect("/adult/adults/edit/" + str(adult_id) + "?err=" + urllib.parse.quote("A grown-up with that name already exists.")); return
        self.redirect("/adult/adults")

    # -- routes: manage chores (grown-up) --
    def route_manage_chores(self):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        chores = chores_detail()
        rows = ""
        for c in chores:
            minor = int(c["value"] or 0)
            dec = int(get_setting("currency_decimals", "2") or 2)
            divisor = 10 ** dec
            desc = c["description"] or ""
            rows += (
                "<tr><td><b>" + esc(c["name"]) + "</b></td>"
                "<td class='chore-desc-cell'>" + (esc(desc) if desc else "<span class='small'>—</span>") + "</td>"
                "<td class='val'>" + esc(fmt_money(minor)) + "</td>"
                "<td class='val'><form method='post' action='/adult/chores/value/" + str(c["id"]) + "' class='inline'>"
                "<input type='number' name='value' step='0.01' min='0' value='" + "{:.2f}".format(minor / divisor) + "'>"
                "<button class='btn ghost small' type='submit'>Save</button></form></td>"
                "<td><a class='btn ghost small' href='/adult/chores/edit/" + str(c["id"]) + "'>Edit</a> "
                "<form method='post' action='/adult/chores/delete/" + str(c["id"]) + "' class='inline' onsubmit='return confirm(\"Delete this chore from the list? Kids recording it will keep their entries.\");'>"
                "<button class='btn bad small' type='submit'>Delete</button></form></td></tr>"
            )
        table = (
            "<table class='table'><thead><tr><th>Chore</th><th>Description</th><th>Value</th><th>Edit value</th><th></th></tr></thead><tbody>"
            + rows + "</tbody></table>" if rows else "<div class='card empty'>No chores on the list yet.</div>"
        )
        body = render_template("chores.html", table=table, error_html=err_html_for(self))
        self.html_page("Manage chores", body, adult=get_adult_from_request(self))

    def route_add_chore(self):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        name = field(form, "name")[:60]
        description = field(form, "description")[:200]
        raw = field(form, "value")
        try:
            dec = int(get_setting("currency_decimals", "2") or 2)
        except Exception:
            dec = 2
        minor = parse_chore_value(raw, dec)
        if minor is not None and minor < 0:
            minor = None
        if not name or minor is None:
            self.redirect("/adult/chores?err=" + urllib.parse.quote("Enter a name and a valid value."))
            return
        with db() as conn:
            try:
                conn.execute("INSERT INTO chore_list (name, value, description) VALUES (?,?,?)", (name, minor, description))
            except Exception:
                self.redirect("/adult/chores?err=" + urllib.parse.quote("A chore with that name already exists."))
                return
        self.redirect("/adult/chores")

    def route_delete_chore(self, chore_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        with db() as conn:
            conn.execute("DELETE FROM chore_list WHERE id=?", (chore_id,))
        self.redirect("/adult/chores")

    def route_update_chore_value(self, chore_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        raw = field(form, "value")
        try:
            dec = int(get_setting("currency_decimals", "2") or 2)
        except Exception:
            dec = 2
        minor = parse_chore_value(raw, dec)
        if minor is None or minor < 0:
            self.redirect("/adult/chores?err=" + urllib.parse.quote("Enter a valid value."))
            return
        with db() as conn:
            conn.execute("UPDATE chore_list SET value=? WHERE id=?", (minor, chore_id))
        self.redirect("/adult/chores")

    # -- routes: chore suggestions (kid-facing) --
    def route_suggest(self, qs):
        adult = get_adult_from_request(self)
        kid_name = qs_get(qs, "kid")
        kids = kids_detail()
        kids_names = [k["name"] for k in kids]
        if kid_name and kid_name not in kids_names:
            kid_name = ""
        err = qs_get(qs, "err")
        notice = qs_get(qs, "notice")
        pass_name = qs_get(qs, "name")
        pass_desc = qs_get(qs, "description")
        pass_val = qs_get(qs, "value")
        edit_id = qs_get(qs, "edit_id")
        err_html = "<div class='warn'>" + esc(err) + "</div>" if err else ""
        notice_html = "<div class='notice'>" + esc(notice) + "</div>" if notice else ""
        avatar_btns = "".join(
            "<button type='button' class='avatar-btn" + (" selected" if k["name"] == kid_name else "") + "' data-name='" + esc(k["name"]) + "' onclick=" + "'goToKid(this)' title='" + esc(k["name"]) + "'>"
            + avatar_html(k, 72)
            + "<span class='avatar-name'>" + esc(k["name"]) + "</span></button>"
            for k in kids)
        avatar_row = "<div class='avatar-row'>" + avatar_btns + "</div>" if avatar_btns else ""
        notice2 = ""
        if not kids:
            notice2 = "<div class='notice'>No kids on the list yet — a grown-up must add them first.</div>"
        elif not kid_name:
            notice2 = "<p class='small'>Tap your avatar to see your suggestions, and to pick who this idea is for.</p>"
        suggestions = []
        if kid_name:
            with db() as conn:
                suggestions = conn.execute("SELECT * FROM chore_suggestions WHERE kid=? ORDER BY id DESC", (kid_name,)).fetchall()
        divisor = 10 ** int(get_setting("currency_decimals", "2") or 2)
        suggestions_html = ""
        if kid_name:
            if not suggestions:
                suggestions_html = "<div class='card empty' style='margin-top:12px'>No suggestions yet — add one below.</div>"
            else:
                cards = []
                for s in suggestions:
                    status = s["status"]
                    if status == "rejected" and str(s["id"]) == edit_id and (pass_name or pass_desc or pass_val):
                        edit_name, edit_desc, edit_val = pass_name, pass_desc, pass_val
                    else:
                        edit_name, edit_desc, edit_val = s["name"], s["description"], "{:.2f}".format(int(s["value"] or 0) / divisor)
                    if status == "approved":
                        badge = "<span class='tag'>Added to chore list</span>"
                    elif status == "rejected":
                        badge = "<span class='tag rejected'>Asked for changes</span>"
                    else:
                        badge = "<span class='tag pending'>Waiting for a grown-up</span>"
                    val_major = int(s["value"] or 0) / divisor
                    desc_html = "<p class='small' style='margin:2px 0'>" + esc(s["description"]) + "</p>" if s["description"] else ""
                    cards.append(
                        "<div class='suggest-card'>"
                        "<div class='row' style='justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:6px'>"
                        "<b>" + esc(s["name"]) + "</b>"
                        "<span>" + badge + "</span></div>"
                        "<p class='small' style='margin:2px 0'>" + esc(fmt_money(int(s["value"] or 0))) + " · suggested value</p>"
                        + desc_html
                        + ("<div class='rationale'><b>Grown-up said:</b> " + esc(s["rationale"]) + "</div>" if s["rationale"] else "")
                        + ("<form method='post' action='/suggest/" + str(s["id"]) + "/update' style='margin-top:8px'>"
                           "<label class='small' for='edit_name_" + str(s["id"]) + "'>Chore</label>"
                           "<input type='text' id='edit_name_" + str(s["id"]) + "' name='name' maxlength='60' value='" + esc(edit_name) + "' required>"
                           "<label class='small' for='edit_desc_" + str(s["id"]) + "'>Description</label>"
                           "<textarea id='edit_desc_" + str(s["id"]) + "' name='description' maxlength='500'>" + esc(edit_desc) + "</textarea>"
                           "<label class='small' for='edit_val_" + str(s["id"]) + "'>Suggested value</label>"
                           "<input type='number' id='edit_val_" + str(s["id"]) + "' name='value' step='0.01' min='0' value='" + esc(edit_val) + "' required>"
                           "<input type='hidden' name='kid' value='" + esc(kid_name) + "'>"
                           "<p style='margin-top:8px'><button class='btn' type='submit'>Update &amp; resubmit</button></p>"
                           "</form>" if status == "rejected" else "")
                        + "</div>"
                    )
                suggestions_html = (
                    "<h3 class='section'>Your suggestions</h3>"
                    "<div style='display:flex;flex-direction:column;gap:10px'>" + "".join(cards) + "</div>"
                )
        body = render_template(
            "suggest.html",
            error_html=err_html,
            notice_html=notice_html,
            avatar_row=avatar_row,
            notice2=notice2,
            suggestions_html=suggestions_html,
            kid_name=esc(kid_name),
            suggest_name=esc(pass_name),
            suggest_description=esc(pass_desc),
            suggest_value=esc(pass_val),
        )
        self.html_page("Suggest a chore", body, adult=adult)

    def route_suggest_submit(self):
        form = parse_form(self)
        kid = field(form, "kid")
        name = field(form, "name")[:60]
        description = field(form, "description")[:500]
        raw = field(form, "value")
        kid_row = get_kid(kid)
        preserve = "name=" + urllib.parse.quote(name) + "&description=" + urllib.parse.quote(description) + "&value=" + urllib.parse.quote(raw)
        if not kid_row:
            self.redirect("/suggest?" + preserve + "&err=" + urllib.parse.quote("Pick who this suggestion is for.")); return
        minor = self._parse_suggested_value(raw)
        if not name or minor is None:
            self.redirect("/suggest?kid=" + urllib.parse.quote(kid) + "&" + preserve + "&err=" + urllib.parse.quote("Enter a chore name and a valid value.")); return
        ts = now_iso()
        with db() as conn:
            conn.execute(
                "INSERT INTO chore_suggestions (kid, name, description, value, status, rationale, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (kid, name, description, minor, "pending", "", ts, ts))
        self.redirect("/suggest?kid=" + urllib.parse.quote(kid) + "&notice=" + urllib.parse.quote("Suggestion sent — a grown-up will review it."))

    def _parse_suggested_value(self, raw):
        try:
            dec = int(get_setting("currency_decimals", "2") or 2)
        except Exception:
            dec = 2
        # same rule as the chore list: a bare whole number is minor units
        # (50 = 50p/cents); a decimal is major units (2.50 = 2.50)
        minor = parse_chore_value(raw, dec)
        if minor is None or minor < 0:
            return None
        return minor

    def route_suggestion_update(self, suggestion_id):
        form = parse_form(self)
        kid = field(form, "kid")
        name = field(form, "name")[:60]
        description = field(form, "description")[:500]
        raw = field(form, "value")
        with db() as conn:
            s = conn.execute("SELECT * FROM chore_suggestions WHERE id=?", (suggestion_id,)).fetchone()
        if not s or s["kid"] != kid:
            self.redirect("/suggest?err=" + urllib.parse.quote("That suggestion no longer exists.")); return
        minor = self._parse_suggested_value(raw)
        if not name or minor is None:
            preserve = ("edit_id=" + str(s["id"]) + "&name=" + urllib.parse.quote(name)
                        + "&description=" + urllib.parse.quote(description)
                        + "&value=" + urllib.parse.quote(raw))
            self.redirect("/suggest?kid=" + urllib.parse.quote(kid) + "&" + preserve
                          + "&err=" + urllib.parse.quote("Enter a chore name and a valid value.")); return
        ts = now_iso()
        with db() as conn:
            conn.execute(
                "UPDATE chore_suggestions SET name=?, description=?, value=?, status='pending', rationale='', updated_at=? WHERE id=?",
                (name, description, minor, ts, suggestion_id))
        self.redirect("/suggest?kid=" + urllib.parse.quote(kid) + "&notice=" + urllib.parse.quote("Suggestion updated and resubmitted — a grown-up will review it again."))

    def route_adult_suggestions(self, qs):
        adult = get_adult_from_request(self)
        if not adult:
            self.redirect("/adult"); return
        notice = qs_get(qs, "notice")
        err = qs_get(qs, "err")
        notice_html = "<div class='notice'>" + esc(notice) + "</div>" if notice else ""
        err_html = "<div class='warn'>" + esc(err) + "</div>" if err else ""
        divisor = 10 ** int(get_setting("currency_decimals", "2") or 2)
        with db() as conn:
            suggestions = conn.execute("SELECT * FROM chore_suggestions ORDER BY id DESC").fetchall()
        rows = []
        for s in suggestions:
            status = s["status"]
            val_major = int(s["value"] or 0) / divisor
            if status == "approved":
                badge = "<span class='tag'>Added to chore list</span>"
            elif status == "rejected":
                badge = "<span class='tag rejected'>Asked for changes</span>"
            else:
                badge = "<span class='tag pending'>Waiting</span>"
            actions = ""
            if status == "pending":
                actions = (
                    "<div class='row' style='gap:6px;flex-wrap:wrap'>"
                    "<form method='post' action='/adult/suggestions/" + str(s["id"]) + "/approve' class='inline' onsubmit='return confirm(\"Add this to the chore list?\");'>"
                    "<button class='btn ok small' type='submit'>Approve</button></form>"
                    "<button type='button' class='btn ghost small' onclick='toggleRationale(" + str(s["id"]) + ")'>Disagree</button>"
                    "</div>"
                    "<form method='post' action='/adult/suggestions/" + str(s["id"]) + "/disagree' id='disagree_" + str(s["id"]) + "' style='display:none;margin-top:6px' class='inline'>"
                    "<textarea name='rationale' rows='2' placeholder='Why are we not adding this? (the kid will see this)' required maxlength='500'></textarea>"
                    "<p style='margin:6px 0 0'><button class='btn small' type='submit'>Send back to kid</button></p>"
                    "</form>"
                )
            elif status == "rejected":
                actions = "<p class='small'>Kid is being asked for changes.</p>"
            elif status == "approved":
                actions = ""
            delete_form = (
                "<form method='post' action='/adult/suggestions/" + str(s["id"]) + "/delete' class='inline' onsubmit='return confirm(\"Delete this suggestion?\");'>"
                "<button class='btn bad small' type='submit'>Delete</button></form>"
            )
            rows.append(
                "<div class='suggest-card'>"
                "<div class='row' style='justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:6px'>"
                "<b>" + esc(s["name"]) + "</b>" + badge + "</div>"
                "<p class='small' style='margin:2px 0'>" + esc(s["kid"]) + " · " + esc(fmt_money(int(s["value"] or 0))) + "</p>"
                + ("<p class='small' style='margin:2px 0'>" + esc(s["description"]) + "</p>" if s["description"] else "")
                + ("<div class='rationale'><b>Reason not to add:</b> " + esc(s["rationale"]) + "</div>" if s["rationale"] else "")
                + actions
                + "<div class='row' style='margin-top:6px;justify-content:flex-end'>" + delete_form + "</div>"
                "</div>"
            )
        list_html = "".join(rows) if rows else "<div class='card empty'>No suggestions yet.</div>"
        body = render_template(
            "suggestions.html",
            error_html=err_html,
            notice_html=notice_html,
            list_html=list_html,
        )
        self.html_page("Chore suggestions", body, adult=adult)

    def route_suggestion_approve(self, suggestion_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        with db() as conn:
            s = conn.execute("SELECT * FROM chore_suggestions WHERE id=?", (suggestion_id,)).fetchone()
            if not s or s["status"] != "pending":
                self.redirect("/adult/suggestions?notice=" + urllib.parse.quote("That suggestion is no longer waiting for approval.")); return
            existing = conn.execute("SELECT id FROM chore_list WHERE name=?", (s["name"],)).fetchone()
            if existing:
                self.redirect("/adult/suggestions?err=" + urllib.parse.quote("A chore with that name already exists on the list — not adding a duplicate.")); return
            conn.execute("INSERT INTO chore_list (name, value, description) VALUES (?,?,?)", (s["name"], int(s["value"] or 0), s["description"] or ""))
            conn.execute("UPDATE chore_suggestions SET status='approved', rationale='', updated_at=? WHERE id=?", (now_iso(), suggestion_id))
        self.redirect("/adult/suggestions?notice=" + urllib.parse.quote("'" + s["name"] + "' added to the chore list."))

    def route_suggestion_disagree(self, suggestion_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        rationale = field(form, "rationale")[:500]
        with db() as conn:
            s = conn.execute("SELECT * FROM chore_suggestions WHERE id=?", (suggestion_id,)).fetchone()
            if not s or s["status"] != "pending":
                self.redirect("/adult/suggestions?notice=" + urllib.parse.quote("That suggestion is no longer waiting for approval.")); return
            if not rationale:
                self.redirect("/adult/suggestions?err=" + urllib.parse.quote("Give a reason for disagreeing — the kid will see it.")); return
            conn.execute("UPDATE chore_suggestions SET status='rejected', rationale=?, updated_at=? WHERE id=?", (rationale, now_iso(), suggestion_id))
        self.redirect("/adult/suggestions?notice=" + urllib.parse.quote("Suggestion sent back to the kid with your reason."))

    def route_suggestion_delete(self, suggestion_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        with db() as conn:
            conn.execute("DELETE FROM chore_suggestions WHERE id=?", (suggestion_id,))
        self.redirect("/adult/suggestions?notice=" + urllib.parse.quote("Suggestion deleted."))

    # -- routes: manage kids (grown-up) --
    def route_manage_kids(self):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        kids = kids_detail()
        rows = ""
        for k in kids:
            has_photo = bool(k["photo"])
            thumb = (
                "<div class='kid-thumb'>" + avatar_html(k, 72)
                + ("<form method='post' action='/adult/kids/photo/delete/" + str(k["id"]) + "' class='photo-x-form'"
                   " onsubmit='return confirm(\"Remove the photo?\");'>"
                   "<button type='submit' class='photo-x' aria-label='Delete this photo' title='Delete this photo'>✕</button></form>" if has_photo else "")
                + "</div>"
            )
            rows += (
                "<div class='kid-card'>"
                + thumb
                + "<div class='kid-info'>"
                + "<div class='kid-name'>" + esc(k["name"]) + "</div>"
                + "<p class='small' style='margin:2px 0 8px'>Payout modifier: " + esc(str(k["modifier"])) + "×"
                + (" · photo on file" if has_photo else " · no photo") + "</p>"
                + "<form method='post' action='/adult/kids/modifier/" + str(k["id"]) + "' class='inline'>"
                + "<label class='small'>Modifier</label>"
                + "<input type='number' name='modifier' step='0.05' min='0' max='5' value='" + esc(str(k["modifier"])) + "'>"
                + "<button class='btn ghost small' type='submit'>Save</button></form>"
                + "<form method='post' action='/adult/kids/photo/" + str(k["id"]) + "' enctype='multipart/form-data' class='inline photo-form' id='kidphoto_form_" + str(k["id"]) + "'>"
                + camera_zone('kidphoto' + str(k["id"]), 'kidphoto_' + str(k["id"]))
                + "<input type='file' id='kidphoto_" + str(k["id"]) + "' name='photo' accept='image/*' hidden>"
                + "</form>"
                + "<a class='btn ghost small' href='/adult/kids/edit/" + str(k["id"]) + "'>Edit</a> "
                + "<form method='post' action='/adult/kids/delete/" + str(k["id"]) + "' class='inline' onsubmit='return confirm(\"Delete this kid? Their chore entries will stay in the log.\");'>"
                + "<button class='btn bad small' type='submit'>Delete kid</button></form>"
                + "</div></div>"
            )
        list_html = rows if rows else "<div class='card empty'>No kids yet — add one below.</div>"
        body = render_template("kids.html", list_html=list_html, error_html=err_html_for(self))
        self.html_page("Manage kids", body, adult=get_adult_from_request(self))

    def route_add_kid(self):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        name = field(form, "name")[:40]
        raw = field(form, "modifier")
        try:
            mod = float(raw) if raw else 1.0
            if mod < 0 or mod > 5:
                raise ValueError
        except Exception:
            mod = None
        if not name or mod is None:
            self.redirect("/adult/kids?err=" + urllib.parse.quote("Enter a name and a valid modifier."))
            return
        with db() as conn:
            try:
                conn.execute("INSERT INTO kid_list (name, modifier) VALUES (?,?)", (name, mod))
            except Exception:
                self.redirect("/adult/kids?err=" + urllib.parse.quote("A kid with that name already exists."))
                return
        self.redirect("/adult/kids")

    def route_delete_kid(self, kid_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        with db() as conn:
            row = conn.execute("SELECT photo FROM kid_list WHERE id=?", (kid_id,)).fetchone()
            conn.execute("DELETE FROM kid_list WHERE id=?", (kid_id,))
        if row and row["photo"]:
            try:
                (PHOTOS / row["photo"]).unlink(missing_ok=True)
            except Exception:
                pass
        self.redirect("/adult/kids")

    def route_update_kid_modifier(self, kid_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        raw = field(form, "modifier")
        try:
            mod = float(raw)
            if mod < 0 or mod > 5:
                raise ValueError
        except Exception:
            self.redirect("/adult/kids?err=" + urllib.parse.quote("Enter a valid modifier (0–5)."))
            return
        with db() as conn:
            conn.execute("UPDATE kid_list SET modifier=? WHERE id=?", (mod, kid_id))
        self.redirect("/adult/kids")

    def route_kid_photo_delete(self, kid_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        with db() as conn:
            row = conn.execute("SELECT photo FROM kid_list WHERE id=?", (kid_id,)).fetchone()
            conn.execute("UPDATE kid_list SET photo='' WHERE id=?", (kid_id,))
        if row and row["photo"]:
            try:
                (PHOTOS / row["photo"]).unlink(missing_ok=True)
            except Exception:
                pass
        self.redirect("/adult/kids")

    # -- routes: manage grown-ups --
    def route_manage_adults(self):
        adult = get_adult_from_request(self)
        if not adult:
            self.redirect("/adult"); return
        adults = get_adults()
        rows = ""
        for a in adults:
            is_self = a["id"] == adult["id"]
            rows += (
                "<tr><td><b>" + esc(a["name"]) + "</b>" + (" <span class='tag'>you</span>" if is_self else "") + "</td><td>"
                + "<a class='btn ghost small' href='/adult/adults/edit/" + str(a["id"]) + "'>Edit</a> "
                + ("<span class='small'>your account</span>" if is_self else
                   "<form method='post' action='/adult/adults/delete/" + str(a["id"]) + "' class='inline' onsubmit='return confirm(\"Delete this grown-up? They will no longer be able to sign in.\");'>"
                   "<button class='btn bad small' type='submit'>Delete</button></form>")
                + "</td></tr>"
            )
        table = (
            "<table class='table'><thead><tr><th>Grown-up</th><th></th></tr></thead><tbody>" + rows
            + "</tbody></table>" if rows else "<div class='card empty'>No grown-ups.</div>"
        )
        err = qs_err(self)
        err_html = "<div class='warn'>" + esc(err) + "</div>" if err else ""
        body = render_template("adults.html", error_html=err_html, table=table)
        self.html_page("Manage grown-ups", body, adult=adult)

    def route_add_adult(self):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        name = field(form, "name")[:40]
        pin = field(form, "pin")
        if not name:
            self.redirect("/adult/adults?err=" + urllib.parse.quote("Enter a grown-up name.")); return
        if len(pin) < 4:
            self.redirect("/adult/adults?err=" + urllib.parse.quote("PIN must be at least 4 characters.")); return
        with db() as conn:
            try:
                conn.execute("INSERT INTO adults (name, pin_hash, session_token) VALUES (?,?,?)",
                             (name, pin_hash(pin), ""))
            except Exception:
                self.redirect("/adult/adults?err=" + urllib.parse.quote("A grown-up with that name already exists."))
                return
        self.redirect("/adult/adults")

    def route_delete_adult(self, adult_id):
        adult = get_adult_from_request(self)
        if not adult:
            self.redirect("/adult"); return
        if adult_id == adult["id"]:
            self.redirect("/adult/adults?err=" + urllib.parse.quote("You can't delete your own account.")); return
        with db() as conn:
            conn.execute("DELETE FROM adults WHERE id=?", (adult_id,))
        self.redirect("/adult/adults")

    # -- routes: settings (grown-up) --
    def route_settings(self):
        adult = get_adult_from_request(self)
        if not adult:
            self.redirect("/adult"); return
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        err = qs_get(qs, "err")
        s = get_settings()
        app_name = (s.get("app_name") or "").strip() or "Pocket Money"
        app_tagline = (s.get("app_tagline") or "").strip()
        dec = int(s.get("currency_decimals") or 2)
        sample = fmt_money(int(round(1234.56 * 10 ** dec)))
        code = esc(s.get("currency_code") or "GBP")
        symbol = esc(s.get("currency_symbol") or "£")
        fmt_us = "checked" if s.get("currency_format") == "us" else ""
        fmt_eu = "checked" if s.get("currency_format") == "eu" else ""
        pos_before = "checked" if s.get("currency_position") == "before" else ""
        pos_after = "checked" if s.get("currency_position") == "after" else ""
        allow_rec = "checked" if get_setting_bool("allow_recording", True) else ""
        exact_ts = "checked" if get_setting_bool("exact_timestamps", False) else ""
        allow_cam = "checked" if get_setting_bool("allow_camera", True) else ""
        allow_resubmit = "checked" if get_setting_bool("allow_resubmit", True) else ""
        delete_photos_on_complete = "checked" if get_setting_bool("week_complete_delete_photos", True) else ""
        week_start_day = week_start_day_setting()
        time_slots_enabled = enabled_time_slots()
        time_slot_required_now = time_slot_required()
        time_slot_checkboxes = "".join(
            "<label class='check'><input type='checkbox' name='time_slot_" + t + "' value='1' " + ("checked" if t in time_slots_enabled else "") + "> " + TIME_SLOT_ICONS[t] + " " + TIME_SLOT_LABELS[t] + "</label>"
            for t in TIME_SLOTS)
        slot_required_checked = "checked" if time_slot_required_now else ""
        weeks_expanded_checked = "checked" if get_setting_bool("weeks_default_expanded", False) else ""
        def _sel(cur, vals):
            return "".join("<option value='" + v[0] + "' " + ("selected" if v[0] == cur else "") + ">" + v[1] + "</option>" for v in vals)
        theme_opts = _sel(s.get("default_theme") or "ocean", [(k, v["label"]) for k, v in THEMES.items()])
        period_opts = _sel(s.get("default_stats_period") or "this_week", [(k, v) for k, v in STAT_PERIODS if k != "custom"])
        week_day_opts = _sel(week_start_day, [(k, v) for k, v in WEEK_DAY_LABELS.items()])
        try:
            max_mb = float(s.get("max_photo_mb") or "5")
        except Exception:
            max_mb = 5.0
        max_mb = max(0.5, min(20.0, max_mb))
        max_mb_str = "{:g}".format(max_mb)

        def radio(name, value, label, checked):
            return ("<label class='radio'><input type='radio' name='" + name + "' value='" + value + "' " + checked + "> " + label + "</label>")

        err_html = "<div class='warn'>" + esc(err) + "</div>" if err else ""
        body = render_template(
            "settings.html",
            error_html=err_html,
            app_name=esc(app_name),
            app_tagline=esc(app_tagline),
            code=code,
            symbol=symbol,
            dec_options="".join("<option value='" + str(i) + "' " + ("selected" if i == dec else "") + ">" + str(i) + "</option>" for i in range(5)),
            format_radios=radio("currency_format", "us", "US (1,234.56)", fmt_us) + radio("currency_format", "eu", "EU (1.234,56)", fmt_eu),
            position_radios=radio("currency_position", "before", "Before amount (£12.00)", pos_before) + radio("currency_position", "after", "After amount (12.00 £)", pos_after),
            sample=esc(sample),
            allow_recording=allow_rec,
            exact_timestamps=exact_ts,
            allow_camera=allow_cam,
            max_mb=esc(max_mb_str),
            theme_opts=theme_opts,
            week_day_opts=week_day_opts,
            delete_photos_on_complete=delete_photos_on_complete,
            weeks_expanded=weeks_expanded_checked,
            time_slot_checkboxes=time_slot_checkboxes,
            time_slot_required_attr=slot_required_checked,
            allow_resubmit=allow_resubmit,
            period_opts=period_opts,
        )
        self.html_page("Settings", body, adult=adult)

    def route_update_settings(self):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        form = parse_form(self)
        code = field(form, "currency_code").upper()[:6] or "GBP"
        symbol = field(form, "currency_symbol").strip()[:4] or "£"
        try:
            dec = int(field(form, "currency_decimals") or "2")
            dec = max(0, min(4, dec))
        except Exception:
            dec = 2
        currency_format = field(form, "currency_format")
        if currency_format not in ("us", "eu"):
            currency_format = "us"
        position = field(form, "currency_position")
        if position not in ("before", "after"):
            position = "before"
        allow_recording = "1" if field(form, "allow_recording") == "1" else "0"
        exact_ts = "1" if field(form, "exact_timestamps") == "1" else "0"
        allow_camera = "1" if field(form, "allow_camera") == "1" else "0"
        default_theme = field(form, "default_theme")
        if default_theme not in THEMES:
            default_theme = "ocean"
        default_stats_period = field(form, "default_stats_period")
        if default_stats_period not in dict(STAT_PERIODS) or default_stats_period == "custom":
            default_stats_period = "this_week"
        week_start_day = field(form, "week_start_day").strip().lower()
        if week_start_day not in DAY_INDEX:
            week_start_day = "saturday"
        app_name = field(form, "app_name").strip()[:40] or "Pocket Money"
        app_tagline = field(form, "app_tagline").strip()[:100]
        enabled_slots_form = [t for t in TIME_SLOTS if field(form, "time_slot_" + t) == "1"]
        if not enabled_slots_form:
            enabled_slots_form = [TIME_SLOTS[0]]
        time_slot_required_val = "1" if field(form, "time_slot_required") == "1" else "0"
        allow_resubmit = "1" if field(form, "allow_resubmit") == "1" else "0"
        week_complete_delete_photos = "1" if field(form, "week_complete_delete_photos") == "1" else "0"
        weeks_default_expanded = "1" if field(form, "weeks_default_expanded") == "1" else "0"
        try:
            max_mb = float(field(form, "max_photo_mb") or "5")
            max_mb = max(0.5, min(20.0, max_mb))
        except Exception:
            max_mb = 5.0

        updates = {
            "app_name": app_name,
            "app_tagline": app_tagline,
            "currency_code": code,
            "currency_symbol": symbol,
            "currency_decimals": str(dec),
            "currency_format": currency_format,
            "currency_position": position,
            "allow_recording": allow_recording,
            "exact_timestamps": exact_ts,
            "allow_camera": allow_camera,
            "default_theme": default_theme,
            "default_stats_period": default_stats_period,
            "week_start_day": week_start_day,
            "allow_resubmit": allow_resubmit,
            "time_slots": ",".join(enabled_slots_form),
            "time_slot_required": time_slot_required_val,
            "weeks_default_expanded": weeks_default_expanded,
            "week_complete_delete_photos": week_complete_delete_photos,
            "max_photo_mb": "{:g}".format(max_mb),
        }
        with db() as conn:
            for k, v in updates.items():
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, v))
        self.redirect("/adult/settings")

    # -- routes: photo serving & kid photo upload --
    def route_photo(self, entry_id):
        with db() as conn:
            row = conn.execute("SELECT photo FROM chores WHERE id=?", (entry_id,)).fetchone()
        if not row or not row["photo"]:
            return self._send(404, "Not found", "text/plain")
        return self._serve_photo(PHOTOS / row["photo"])

    def route_serve_kid_photo(self, kid_id):
        with db() as conn:
            row = conn.execute("SELECT photo FROM kid_list WHERE id=?", (kid_id,)).fetchone()
        if not row or not row["photo"]:
            return self._send(404, "Not found", "text/plain")
        return self._serve_photo(PHOTOS / row["photo"])

    def route_kid_photo_upload(self, kid_id):
        if not get_adult_from_request(self):
            self.redirect("/adult"); return
        try:
            fields = parse_multipart(self)
        except Exception as e:
            self.redirect("/adult/kids?err=" + urllib.parse.quote(str(e))); return
        photo_field = fields.get("photo")
        if not photo_field or photo_field[0] != "file" or not photo_field[2]:
            self.redirect("/adult/kids?err=" + urllib.parse.quote("Choose a photo to upload.")); return
        fname, data = photo_field[1], photo_field[2]
        if len(data) > max_photo_bytes():
            self.redirect("/adult/kids?err=" + urllib.parse.quote("Photo is too large (max " + max_photo_mb_str() + ").")); return
        ext = detect_image(fname, data)
        if ext is None:
            self.redirect("/adult/kids?err=" + urllib.parse.quote("Photo must be a real JPG/PNG/GIF/WEBP image.")); return
        with db() as conn:
            kid = conn.execute("SELECT photo FROM kid_list WHERE id=?", (kid_id,)).fetchone()
            if not kid:
                self.redirect("/adult/kids?err=" + urllib.parse.quote("That kid no longer exists.")); return
            if kid["photo"]:
                try:
                    (PHOTOS / kid["photo"]).unlink(missing_ok=True)
                except Exception:
                    pass
            photo_name = "kid_" + str(kid_id) + "." + ext
            (PHOTOS / photo_name).write_bytes(data)
            conn.execute("UPDATE kid_list SET photo=? WHERE id=?", (photo_name, kid_id))
        self.redirect("/adult/kids")

    def _serve_photo(self, path):
        if not path.exists():
            return self._send(404, "Not found", "text/plain")
        ext = path.suffix.lstrip(".").lower()
        content_type = FORMATS.get(ext, "application/octet-stream")
        self._send(200, path.read_bytes(), content_type)


def run():
    init_db()
    print("Pocket Money v11")
    print("Serving on http://localhost:" + str(PORT))
    for ip in lan_ips():
        print("   also on  http://" + ip + ":" + str(PORT) + "  (other devices on this network)")
    print("SQLite DB: " + str(DB_PATH))
    print("Photos: " + str(PHOTOS))
    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run()
