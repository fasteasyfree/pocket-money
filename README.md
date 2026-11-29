# Pocket Money (v11)

A small household chore tracker: kids record chores (with photos), grown-ups
approve or reject submissions, and pocket money is paid out weekly.

- Documentation: `docs/USER_GUIDE.md` (how to use it)
- Feature inventory: `docs/FEATURES.md` (everything the app does)
- `app.py` — server (Python 3, no dependencies)
- `templates/` — HTML for every page (see `app.py` for the render helper)
- `style.css` — styling and themes
- `seed.py` — test-data seeder (`python3 seed.py [--force]`)
- `Dockerfile` / `docker-compose.yml` — deployment (`docker compose up --build`)

Run it: `python3 app.py` (defaults to port 8079; `PORT=9001` to override).
Data lives in `pocket_money.db` / `photos/` / `backups/` next to the app
(or per `POCKET_MONEY_DB` / `POCKET_MONEY_PHOTOS` / `POCKET_MONEY_BACKUP_DIR`).
