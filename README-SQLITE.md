# Wiz SQLite setup

Run from the extracted bot directory with Python 3.10+ and SQLite 3.35+.

```sh
python -m pip install -r requirements.txt
python main.py
```

SQLite creates `data/wiz.sqlite3` on first start. To use a persistent volume, set
`SQLITE_DB_PATH=/data/wiz.sqlite3` and mount the volume at `/data`. Keep one
polling instance and its database, WAL, and backups on the same local volume.
Use UTC on the host for the bot's timestamp comparisons.

## Bring over your existing database

Stop the old bot before exporting its final backup. Use its latest plain
`.sql` or `.sql.gz` PostgreSQL COPY dump. Run this before first starting the
updated bot or choose a new SQLite path.

```sh
python migrate_postgres_dump.py old-backup.sql.gz data/wiz.sqlite3
```

Add `--split-db /path/to/split_bot.db` to import the previous local audit
history too. The migration reports the number of rows copied per table and
requires a new output filename.

## Back up or restore from Telegram

Open the bot owner's private chat and send `/backup`. **Export SQLite** sends
a snapshot as a document. **Import SQLite** asks for a snapshot and confirmation,
then saves a rollback copy and replaces the database contents in one transaction.

The bot sends and pins a backup on startup when overdue, then every six hours.
It keeps local copies for seven days in the `backups/` directory beside the
database. The scheduled snapshot covers the SQLite database, including its
audit tables. The existing daily text-log archive runs separately.

If a backup exceeds Telegram's 20 MB download limit, stop the bot and use the
server with the same `SQLITE_DB_PATH` setting.

```sh
python backup_storage.py /path/to/wiz_backup.sqlite3
```
