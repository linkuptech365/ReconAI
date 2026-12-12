# Finance Web

English | [简体中文](README.md)

A Flask + SQLite finance data hub. Import bank statements, invoices and cost data in one place, then reconcile, split and slot records per project, with a dashboard, scheduled backups and multi-entity support.

## Features

- **Multiple business entities**: manage entities, currencies and the brand name in Settings; data is separated per entity.
- **Data import**: import bank statements and invoices from Excel / CSV. Bank statements can use **AI header recognition** (any OpenAI-compatible endpoint), plus per-entity import rules.
- **Project canvas**: card pool, split, slot, ignore and archive. **AI reconciliation suggestions** are read-only; a person confirms before anything is written.
- **Dashboard**: gross profit, net profit and other summary cards by entity and currency.
- **Backups**: daily hot backups with retention rotation; admins can back up, download and restore online.
- **Accounts**: admin and regular roles; admins can add users and reset passwords.

## Quick start

Requires Python 3.10+ (3.12 recommended).

```bash
pip install -r requirements.txt
python app.py
```

Open <http://127.0.0.1:5000>. The server runs on waitress and listens on loopback only by default. To expose it, set the environment variable `HOST=0.0.0.0`; in production, put Nginx in front.

**First login**: username `admin`, password `admin`. Change the password right after signing in.

## Configuration

Everything is optional. Copy `config.example.yaml` to `config.yaml` (git-ignored) and edit as needed. The file location can also be set with the `FINANCE_CONFIG` environment variable.

| Key | Description |
| --- | --- |
| `database.path` | Database path. Defaults to `data/finance.db`, created automatically if missing. If your database has a different file name, set it here explicitly |
| `brand` | Initial brand name and subtitle for a fresh environment |
| `entities` | Entity seeding, default entity and aliases |
| `import_profiles` | Per-entity bank statement header row, column mapping and account name |
| `backup` | Auto backup switch, time, retention days and directory |
| `ai` | AI header recognition endpoint, model and timeout. Prefer the `AI_API_KEY` environment variable for the key |
| `security.secret_key` | Session secret; the `SECRET_KEY` environment variable takes priority. If neither is set, one is generated and stored in the data directory |

Database path resolution: `database.path` in `config.yaml` wins; otherwise `data/finance.db` is used.

## Deployment

### Docker

```bash
mkdir -p config && cp config.example.yaml config/config.yaml
docker compose up -d --build
```

The database, backups, uploads and config are mounted at `./data`, `./backups`, `./uploads` and `./config`, so rebuilding the container keeps your data. Only `127.0.0.1:5000` is published by default.

### Windows service

Run `install_service.bat` as administrator to register the app as an auto-start Windows service through NSSM; run `uninstall_service.bat` to remove it. NSSM must be installed and on PATH (see the script output).

### Build a release package

```bash
python build_release.py            # creates a release folder and zip under dist/
python build_release.py --no-zip   # folder only
```

The package excludes databases, backups, uploads, local config and debug scripts. A fresh empty database is created on first start.

## Project layout

```
app.py              application entry point
config.py           config loading and database path resolution
core/               business logic (reconciliation, card pool, backup, AI, auth)
routes/             Flask blueprints
templates/          page templates
static/             frontend assets
modules/            extension modules
build_release.py    release package builder
Dockerfile / docker-compose.yml   container deployment
```

## Data safety

- `data/`, `backups/`, `uploads/` and `config.yaml` are git-ignored. Never commit real business data.
- Take a manual backup under Settings, Data Backup and Restore, before upgrading.
