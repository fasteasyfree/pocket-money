# Pocket Money — Functionality inventory (v11)

This document records every feature of the application, so nothing can be lost
in future refactoring. It was compiled from a full read of `app.py` during the
v11 refactor and re-verified against the running app (see each feature's
"Verified" status). All routes are plain HTTP (no framework); the app is a
single-file Python server.

Legend: ✅ verified by actually running the flow during the v11 test pass.

## Authentication & access control
- ✅ Grown-up sign-in by name + PIN (`/adult`), sessions via signed cookie
  (HttpOnly, SameSite=Lax, 30-day expiry). PIN hashes are stored as SHA-256 of
  the PIN (`adult-v11` scheme). Existing v10-era databases still work: logins
  also accept legacy name-dependent hashes (`adult-v3` scheme).
- ✅ First-run setup: a blank database shows a one-time "set up the first
  grown-up" form (`/adult` → `/adult/setup`). PINs must be ≥4 characters and
  the confirmation must match.
- ✅ Sign-out clears the stored session token and expires the cookie
  (`/adult/logout`).
- ✅ Grown-up-only pages redirect to the sign-in page when unauthenticated:
  `/adult` (approvals), `/adult/settings`, `/adult/chores`, `/adult/kids`,
  `/adult/adults`, `/adult/suggestions`, `/adult/weeks`, `/adult/week-complete`,
  `/adult/backups`, `/adult/kids/photo/<id>` (upload), and the `/adult/*`
  edit routes.
- ✅ Kids are not identified — anyone can record a chore for any kid, matching
  the original design (the family trust model is "the people in the
  household").

## Recording a chore (kid side)
- ✅ Page `/add`: pick kid (avatar buttons), chore (from the predefined chore
  list), date, time-of-day slot, description (optional, ≤1000 chars), and an
  optional photo.
- ✅ Value is computed automatically: `chore.value × kid.modifier`, rounded to
  the nearest minor unit.
- ✅ Time-of-day slots: morning/afternoon/evening — configurable which slots
  are enabled and whether one is required (settings). Invalid/unknown slots
  are silently dropped; a missing slot is an error only when required.
- ✅ Photo upload (JPG/PNG/GIF/WEBP, verified by magic bytes not extension;
  max size configurable 0.5–20 MB), with capture-via-camera controls when the
  camera is allowed, plus client-side preview and a delete button.
- ✅ Grown-ups recording a chore are redirected to approvals with an error;
  recording can be turned off entirely (settings, `allow_recording`).
- ✅ New entries start as `pending`.
- ✅ Re-submitting a rejected chore (`/resubmit/<id>`): allowed only when
  re-submits are enabled in settings, the chore is not blocked, and it is in
  the rejected state. A `no_resubmit` flag per entry can block it.

## Approvals (grown-up side)
- ✅ Page `/adult` (approvals dashboard) with status tabs: Pending / Approved /
  Rejected / All (counts in the tab labels).
- ✅ Approve a pending entry (`/adult/approve/<id>`) with an optional note
  (≤300 chars) → status `approved`.
- ✅ Reject a pending entry (`/adult/reject/<id>`) with a required reason
  (≤400 chars) → status `rejected`.
- ✅ Delete any entry that is not pending (`/adult/delete/<id>`) — deletes the
  chore photo file too. Pending entries cannot be deleted from the approvals
  page (delete buttons only render on approved/rejected/all tabs).
- ✅ Block/allow re-submit per entry (`/adult/no-resubmit/<id>`), shown with a
  confirm dialog; toggles the per-entry `no_resubmit` flag.
- ✅ Grown-ups see the Home page as a dashboard (approvals summary + the Manage
  grid) instead of the recording UI.

## Chore list
- ✅ Grown-up page `/adult/chores`: add/edit value/delete predefined chores.
  Values are stored as whole minor units; entry rule — a bare whole number is
  minor units (20 = £0.20), a decimal is major units (2.50 = £2.50).
- ✅ ✅ Edit a chore (`/adult/chores/edit/<id>`) — rename and set the value.
  Renaming also updates the `chore` field of recorded entries so history stays
  consistent.
- ✅ Duplicate chore names are rejected with an error; deletes do not affect
  existing entries (only the list).

## Kids
- ✅ Page `/adult/kids` (manage kids): add (name + modifier), edit, delete,
  per-kid payout modifier (0–5, default 1.0), per-kid avatar photo
  (upload/capture/delete, same rules as chore photos).
- ✅ ✅ Edit a kid (`/adult/kids/edit/<id>`) — rename and set the modifier.
  Renaming updates the `kid` field of recorded entries and of chore
  suggestions.
- ✅ Duplicate names rejected; photos are deleted when a kid is deleted.
- ✅ Kids' avatars render as initials + generated SVG colour, or as the uploaded
  photo, wherever they are used (Home, My chores, Record a chore, Stats, kid
  suggestions).

## Grown-ups
- ✅ Page `/adult/adults`: list grown-ups (with the current user marked "you"),
  add (name + PIN ≥4, name uniqueness enforced), delete (you cannot delete
  your own account), ✅ and edit (`/adult/adults/edit/<id>`) — rename. Editing
  the current grown-up's name logs out that session (a fresh sign-in is
  required).
- ✅ Grown-up display names are used for sign-in and page identity.

## Chore suggestions (kid → grown-up)
- ✅ Kid page `/suggest`: pick who the idea is for (tap your avatar), then
  chore name (≤60), brief description (≤500), suggested value. Entries are
  shown as cards with a status badge:
  - *Waiting for a grown-up* (pending) — nothing to do.
  - *Added to chore list* (approved) — confirmation.
  - *Asked for changes* (rejected) — shows the grown-up's rationale plus an
    inline edit form (name/description/value) with **Update & resubmit**.
- ✅ Grown-up page `/adult/suggestions`: review all suggestions newest-first.
  For pending ones: **Approve** (adds the chore to the chore list — blocked if
  a chore with that name exists) or **Disagree** (prompts for a rationale,
  sends it back to the kid with the reason). Can also delete any suggestion.
- ✅ A rejected suggestion remains editable/resubmittable by the kid; an
  approved one is locked.

## Stats & reporting
- ✅ Page `/stats`: period filter (today / this week / 7 days / 30 days /
  month-to-date / last month / all time / custom range), kid toggle buttons
  (multi-select, combine several kids), and a default period from settings.
- ✅ Summary cards: approved value, pending value + count, total entries,
  preferred chore (by approved value then count).
- ✅ Charts: per-kid approved bars (grown-ups, all-kids scope), chore-type pie
  + status donut (side by side), per-chore approved bars, and a stacked
  earnings-per-day (or per-month when the period spans >45 days) chart.
- ✅ ✅ CSV export (`/stats/export`) — downloads the current selection (period +
  kids) as CSV with kid, chore, date, time slot, status, value, reason, note,
  description and timestamps.
- ✅ Grown-ups see an extra "Week payout" card on Stats linking to the week
  payout review.

## My chores (kid side)
- ✅ Page `/mine`: pick your avatar, see your entries grouped into weeks with
  per-week count, approved value, week completion badge, and a delta vs the
  average of previous weeks (▲/▼/≈ avg, or "first week"). Weeks expand by
  default when the `weeks_default_expanded` setting is on.
- ✅ Each entry shows the photo, status (colour-coded), time-of-day tag,
  value, reason/note, friendly timestamp (or exact timestamp when enabled),
  and, for rejected chores, a Re-submit button (or a note that it is blocked /
  disabled).

## Weeks & payout
- ✅ Weeks are defined by the configurable week-start day (default Saturday).
- ✅ Grown-up page `/adult/week-complete`: review the current week — entries,
  approvals, pending, rejected, photo count — and **Mark week complete**.
  Pending entries are explicitly called out as not being approved by the
  action. Completing a week:
  - deletes the target week's photo uploads (when the
    `week_complete_delete_photos` setting is on);
  - marks the target week and any earlier weeks with entries that were never
    paid out as complete (keeping their photos);
  - saves a database backup;
  - does NOT affect other data.
- ✅ Grown-up page `/adult/weeks`: list all weeks with entries and completion
  status, with a per-week "Mark complete" action; current week tagged.
- ✅ Stats “This week so far” preset uses the same week definition.
- ✅ My chores groups entries by the same week definition.

## Backups
- ✅ Automatic backup on week completion (plain SQLite copies, timestamped,
  in `backups/`).
- ✅ ✅ Grown-up page `/adult/backups`: list backups (name, created, size),
  manual create (`/adult/backups/create`), download (`/adult/backups/download/<name>`,
  name validated against traversal).

## Settings (grown-up)
- ✅ Page `/adult/settings` — one form covering:
  - Branding: app name, tagline.
  - Currency: code, symbol, 0–4 decimal places, US/EU number format, symbol
    position (before/after), with a live sample. All display-only.
  - Display: allow recording; exact vs friendly timestamps.
  - Camera: allow capture; max photo size (0.5–20 MB).
  - Appearance: default theme (Ocean/Forest/Sunset/Lavender/Rose/Midnight).
  - Weeks: week start day; delete photos on week completion; weeks expanded by
    default.
  - Time slots: which of morning/afternoon/evening are enabled (at least one)
    and whether required.
  - Re-submissions: allow kids to re-submit rejected chores.
  - Stats: default stats period.
- ✅ ✅ Settings are saved via `/adult/settings` (full form, POST).
- ✅ Theme switcher in the nav bar (cookie `pm_theme`, remembered for a year).

## Theming & layout
- ✅ Six themed variants via `[data-theme]` on `<html>` (Ocean/Forest/Sunset/
  Lavender/Rose/Midnight). The cookie overrides the configured default.
- ✅ Avatars keep identical geometry across pages (shared `.avatar-link` /
  `.avatar-btn` rules), so icons do not jump between screens.
- ✅ The pie chart and the status donut sit side by side (collapsing below
  640 px).

## Data integrity & details
- ✅ SQLite database with migrations (`no_resubmit`, `time_slot` columns added
  on older schemas). Tables: `chores`, `kid_list`, `chore_list`, `adults`,
  `settings`, `week_completions`, `chore_suggestions`.
- ✅ Photos stored next to the database (or in the configured photos
  directory) — one file per entry/kid, named `<id>.<ext>` / `kid_<id>.<ext>`.
- ✅ Backup files are stored in a sibling `backups/` directory (configurable).
- ✅ All dynamic content is HTML-escaped.
- ✅ Uploads are validated by magic bytes; filesystem writes are scoped to the
  photos directory.
- ✅ Time-slot/currency values validated and clamped (0–4 decimals, 0.5–20 MB
  photos, 0–5 modifiers, etc.).
- ✅ 404 and error pages; server errors are surfaced as friendly messages.

## New in v11 (this refactor)
- ✅ Edit chores (name + value), kids (name + modifier) and grown-ups (name) —
  see the pages above.
- ✅ HTML extracted from `app.py` into `templates/*.html` (base layout, nav,
  manage section, entry card, and every page). The Python code keeps only
  logic, data access and chart generation.
- ✅ Code review: top-level imports (no inner `import math`/`csv`), cached
  stylesheet (mtime-checked), kid-photo upload/serve split into separate
  routes, single `manage_section()` helper, manage pages now display errors
  (they were silently dropped in v10).
- ✅ Links styled as buttons: every `<a class='btn ...'>` (Edit, Back, Settings,
  Export CSV, Open approval screen, week payout review, download) is rendered
  with the same button look as `<button class='btn'>` elements.
- ✅ Adult Home `Manage` boxes are themselves the clickable target (anchor with
  hover colour/border/lift and focus ring); the unused inner button link was
  removed. Keyboard-focusable, touch-friendly.

## Not a feature (by design)
- ⚠️ No multi-household support; a single instance serves a single household.
- ⚠️ No per-user accounts for kids (same trust model as v10).
- ⚠️ No rate limiting or CSRF tokens (local network app; SameSite=Lax cookies
  for the session).
- ⚠️ No data export of the raw database (only a timestamped backup + CSV
  stats export).
