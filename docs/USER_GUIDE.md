# Pocket Money — User Guide

Pocket Money is a small household chore tracker. Kids record the chores they
did (with a photo if they want); grown-ups review and approve the
submissions, and pocket money is paid out weekly.

**Screenshots:** none in this version — everything in this guide is written
against the live app, and every flow described here was actually exercised
during the v11 test pass.

## Installation

### Option A — Docker (as deployed)
```sh
docker compose up --build
```
The app serves on `http://localhost:8079`. Data (database, photos, backups)
lives in the `pocket-money-v11-data` volume.

### Option B — plain Python (local dev / testing)
Requires Python 3.10+ (no dependencies).
```sh
python3 app.py            # serves on http://localhost:8079
PORT=9001 python3 app.py  # override the port
```
Data is created next to `app.py`: `pocket_money.db`, `photos/` and `backups/`.
You can point elsewhere with `POCKET_MONEY_DB`, `POCKET_MONEY_PHOTOS` and
`POCKET_MONEY_BACKUP_DIR`.

### Seeding test data (optional)
```sh
python3 seed.py            # adds 3 kids, 2 grown-ups (Dad/Mom, PIN 1234),
                           # a few chores, ~30 entries across the last ~4 weeks
python3 seed.py --force    # add entries even if the chores table is not empty
```
Existing rows are never overwritten (only PINs for missing grown-ups are set).

## How it works

### 1. First run — create the first grown-up
Open the app. With an empty database you see **Welcome — set up the first
grown-up**. Enter your name and a PIN (4+ characters). That's the first
account; the app is otherwise open to anyone who can reach the URL (a private
network is assumed).

### 2. Grown-up: set up the basics
Sign in → the Home page shows the approvals dashboard and a **Manage** grid:
- **Kids** — add each kid, set their payout modifier (1.0 = base, 0.75 = 75%,
  1.25 = 125%…), and optionally upload an avatar photo.
- **Chore list** — add the chores kids may record, each with a value
  (a bare whole number means minor units, e.g. `20` = £0.20; a decimal means
  major units, e.g. `2.50` = £2.50).
- **Grown-ups** — add other grown-ups (name + PIN). You cannot delete your
  own account.
- **Settings** — currency, display, week definition, time slots, camera
  permissions, default theme, default stats period, re-submissions, branding.

### 3. Kids record chores
A kid opens the app, taps their avatar, picks the chore, the date and the
time of day, optionally adds a description and a photo, and presses
**Record chore**. The value is computed automatically as
`chore value × kid modifier`.

If a kid wants a new chore, they tap **Suggest a chore** and submit it — a
grown-up either approves it (it gets added to the chore list) or sends it
back with a reason; the kid can then update and resubmit.

### 4. Grown-up: review submissions
Open **Approvals**. Each pending entry shows the kid, the chore, date, time
slot, photo, description and the computed value. For each one:
- **Approve** with an optional note — the chore is confirmed done; the
  value counts towards the payout.
- **Reject** with a reason — the kid is told why and can fix and re-submit
  (unless blocked or disabled in settings).

Rejected entries show a **Block re-submit** / **Allow re-submit** toggle.
Approved/rejected entries can be deleted (pending entries cannot).

### 5. Stats & export
**Stats** summarises the period (today / this week / 7/30 days / month /
last month / all time / custom): totals, preferred chore, per-kid bars,
per-chore pie, status donut and an earnings chart. Tap a kid's avatar to
include/exclude them, or **Export CSV** to download the current selection.

### 6. Weekly payout
**Weeks** (or the Week payout card on Stats / Home) shows this week's entries
and payout. **Mark week complete** pays the week out: the entries are kept,
this week's photo uploads are removed (if enabled), earlier weeks with
entries never paid out are marked complete too (keeping their photos), and a
database backup is saved automatically.

### 7. Backups
**Backups** lists automatic backups (created on week completion) and lets you
create one manually and download any backup file.

## Editing (grown-up)
- **Chores** — value can be edited inline on the chores page; use **Edit name**
  to rename a chore and set its value (renaming also renames the chore in
  recorded entries).
- **Kids** — use **Edit** to rename a kid and set their modifier (entries and
  suggestions are updated to the new name).
- **Grown-ups** — use **Edit** to rename a grown-up (the renamed grown-up
  signs in again with the same PIN).

## Notes & caveats
- **Single household.** There is no multi-tenant or group concept.
- **Kids are not accounts.** Recording is open to anyone with access to the
  URL; use a private network.
- **Display-only currency.** Changing settings never converts stored values;
  stored amounts are interpreted in the configured currency.
- **Weeks define payouts.** Choose the week-start day that matches when
  pocket money is actually paid out.

## Verification
Every flow in this guide was exercised against the v11 build during the
documentation pass (v11 app + v10 app compared page-by-page for identical
output):
- Home, Record a chore, My chores, Stats (several periods + kid toggles),
  Suggest a chore, Approvals (all tabs), Settings, Backups, Weeks,
  Week complete, Manage chores/kids/adults, Suggestions — all render as
  expected, identical to v10.
- Kid multipart submission with photo uploads, approve, reject, re-submit,
  block/allow re-submit, week completion (with backup + photo deletion +
  earlier-week auto-completion), suggestion submit → approve (adds to chore
  list), chore/kid/adult edits (including rename propagation to entries),
  CSV export and legacy PIN hash compatibility — all verified.
- v10 vs v11: all pages identical modulo whitespace (manage pages intentionally
  gain Edit buttons).
