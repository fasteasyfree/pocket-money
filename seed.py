#!/usr/bin/env python3
"""Seed Pocket Money v11 with dummy data for testing.

Adds (safely, without overwriting anything that exists):
  • three kids (Alice, Ben, Chloe)
  • two grown-ups (Dad, Mom), both with PIN `1234`
  • a few default chores (with descriptions), only if the chore list is empty
  • ~30 submitted chores spanning the last ~4 weeks, spread across the
    pending / approved / rejected states (with a few photo uploads and a
    few rejected-and-blocked re-submissions)

Kids, grown-ups and chores are only added if missing — existing rows are left
untouched (including an existing grown-up's PIN). Entries are only created
when the chores table is empty, so re-running never duplicates test data;
pass --force to add entries anyway.

Usage:
    python3 seed.py            # seed a fresh database
    python3 seed.py --force    # add entries even if chores already exist

Everything is stored in the app's own database and photos directory
(same POCKET_MONEY_DB / POCKET_MONEY_PHOTOS settings as the app).
"""
import argparse
import random
import struct
import sys
import zlib
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app as pm

KIDS = [
    ("Alice", 1.0, (37, 99, 235)),      # blue
    ("Ben", 0.75, (5, 150, 105)),       # green
    ("Chloe", 1.25, (234, 88, 12)),     # orange
]

# Default chores (name, minor units, description) — only used if the list is empty.
DEFAULT_CHORES = [
    ("Homework", 150, "Finish all your homework and maths worksheets before bedtime."),
    ("Plate spinning", 120, "Clear the table and tidy up the kitchen after dinner."),
    ("Tidy bedroom", 200, "Pick up laundry and toys, and make your bed neatly."),
    ("Take out trash", 90, "Empty the bin and put the bag out in the evening."),
    ("Walk the dog", 150, "Take the dog for a walk and bring them back by dinner time."),
]

TIME_SLOTS = ["morning", "afternoon", "evening"]

APPROVED_NOTES = [
    "Great job!",
    "Well done!",
    "Excellent work.",
    "Nice and neat.",
    "You rock.",
    "Thanks a ton!",
]

REJECTED_REASONS = [
    "Not done properly — please do it again.",
    "Check the photo — it doesn't show the work.",
    "Not done yet.",
    "These needed a bit more care.",
]

PHOTO_PROBABILITY = 0.35
BLOCK_PROBABILITY = 0.25  # share of rejected entries marked "no re-submit"

# Weighted spread of entry dates, in days back (recent-heavy), reaching
# back ~3.5 weeks so week grouping and the week-complete flow can be tested.
DATE_BUCKETS = [
    (0, 7, 13),      # this week
    (8, 14, 9),      # ~2 weeks back
    (15, 25, 8),     # oldest week
]


def tiny_png(color):
    """Return a 40x40 solid-colour PNG (valid image, no dependencies)."""
    width = height = 40
    r, g, b = color

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))

    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    raw = b"".join(b"\x00" + bytes([r, g, b]) * width for _ in range(height))
    idat = chunk(b"IDAT", zlib.compress(raw))
    iend = chunk(b"IEND", b"")
    return signature + ihdr + idat + iend


def entry_date(rng, days_ago):
    d = datetime.now().date() - timedelta(days=days_ago)
    hour = rng.randint(17, 20)
    minute = rng.choice([0, 15, 30, 45])
    return datetime.combine(d, datetime.min.time()) + timedelta(hours=hour, minutes=minute)


def main():
    parser = argparse.ArgumentParser(description="Seed Pocket Money v11 with dummy data.")
    parser.add_argument("--force", action="store_true",
                        help="add entries even if the chores table is not empty")
    args = parser.parse_args()

    pm.init_db()
    print("Pocket Money v11 — seeding dummy data")
    print("DB: " + str(pm.DB_PATH))
    print("Photos: " + str(pm.PHOTOS))
    print()

    rng = random.Random(42)

    # --- kids ---
    with pm.db() as conn:
        existing_kids = {r["name"] for r in conn.execute("SELECT name FROM kid_list")}
        created_kids = []
        for name, modifier, _ in KIDS:
            if name not in existing_kids:
                conn.execute("INSERT INTO kid_list (name, modifier) VALUES (?,?)", (name, modifier))
                created_kids.append(name)

    # --- grown-ups (PIN 1234 each) ---
    with pm.db() as conn:
        existing_adults = {r["name"] for r in conn.execute("SELECT name FROM adults")}
        created_adults = []
        for name in ("Dad", "Mom"):
            if name not in existing_adults:
                conn.execute("INSERT INTO adults (name, pin_hash, session_token) VALUES (?,?,?)",
                             (name, pm.pin_hash("1234"), ""))
                created_adults.append(name)

    # --- chore list (only fill a missing/empty one; never replace) ---
    with pm.db() as conn:
        existing_chores = conn.execute("SELECT name FROM chore_list").fetchall()
        created_chores = []
        if len(existing_chores) == 0:
            for name, value, description in DEFAULT_CHORES:
                conn.execute("INSERT INTO chore_list (name, value, description) VALUES (?,?,?)",
                             (name, value, description))
                created_chores.append(name)
        chore_list = [(r["name"], int(r["value"] or 0)) for r in
                      conn.execute("SELECT name, value FROM chore_list")]

    # --- entries ---
    with pm.db() as conn:
        existing_entries = conn.execute("SELECT COUNT(*) AS n FROM chores").fetchone()["n"]

    stats = {"approved": 0, "pending": 0, "rejected": 0}
    created_entries = created_photos = blocked = 0
    if existing_entries and not args.force:
        print(f"Skipping entries — the chores table already holds {existing_entries} "
              f"entr{'y' if existing_entries == 1 else 'ies'}.")
        print("Re-run with --force to add a batch anyway.")
    else:
        buckets = []
        for low, high, n in DATE_BUCKETS:
            buckets.extend(rng.randint(low, high) for _ in range(n))
        rng.shuffle(buckets)

        for days_ago in buckets:
            kid_name, kid_modifier, kid_color = rng.choice(KIDS)
            chore_name, chore_value = rng.choice(chore_list)
            created_at = entry_date(rng, days_ago)
            chore_date = created_at.strftime("%Y-%m-%d")
            time_slot = rng.choice(TIME_SLOTS)
            value = int(round(chore_value * kid_modifier))

            roll = rng.random()
            if roll < 0.45:
                status = "approved"
            elif roll < 0.70:
                status = "pending"
            else:
                status = "rejected"

            if status == "approved":
                note = rng.choice(APPROVED_NOTES)
                reason = ""
                updated_at = created_at + timedelta(hours=rng.randint(2, 5))
            elif status == "pending":
                note = ""
                reason = ""
                updated_at = created_at
            else:
                note = ""
                reason = rng.choice(REJECTED_REASONS)
                updated_at = created_at + timedelta(hours=rng.randint(3, 6))

            no_resubmit = 0
            if status == "rejected" and rng.random() < BLOCK_PROBABILITY:
                no_resubmit = 1
                blocked += 1

            with pm.db() as conn:
                cur = conn.execute(
                    "INSERT INTO chores (kid, chore, description, chore_date, time_slot, photo, status,"
                    " reason, note, value, no_resubmit, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (kid_name, chore_name, "", chore_date, time_slot, "", status, reason, note, value,
                     no_resubmit, created_at.isoformat(timespec="seconds"),
                     updated_at.isoformat(timespec="seconds")))
                new_id = cur.lastrowid

            want_photo = rng.random() < PHOTO_PROBABILITY
            if want_photo:
                photo_name = f"{new_id}.png"
                (pm.PHOTOS / photo_name).write_bytes(tiny_png(kid_color))
                with pm.db() as conn:
                    conn.execute("UPDATE chores SET photo=? WHERE id=?", (photo_name, new_id))
                created_photos += 1

            stats[status] += 1
            created_entries += 1

    # --- report ---
    print("Kids:   " + (", ".join(created_kids) + " (created)" if created_kids
                       else "already exist — kept"))
    print("Grown-ups: " + (", ".join(created_adults) + " (created, PIN 1234 each)" if created_adults
                       else "already exist — kept (existing PINs untouched)"))
    print("Chores: " + ("added: " + ", ".join(created_chores) if created_chores
                       else "already exist — kept"))
    if existing_entries and not args.force:
        print("Entries: skipped")
    else:
        print(f"Entries: {created_entries} added across the last ~4 weeks  "
              f"({stats['approved']} approved, {stats['pending']} pending, "
              f"{stats['rejected']} rejected; {created_photos} with photos; "
              f"{blocked} rejected-and-blocked)")
    print()
    print("Sign in as 'Dad' or 'Mom' with PIN 1234.")


if __name__ == "__main__":
    main()
