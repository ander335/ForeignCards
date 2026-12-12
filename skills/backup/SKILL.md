---
name: backup
description: Back up the Neon database to local PC. Use when the user asks to backup data, create a database backup, or run the backup script.
---

Run `backup_db.bat` to create a local timestamped backup from the Neon database:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "Set-Location 'G:\projects\ForeignCards'; .\backup_db.bat"
```

Optional flags:
* `--compress`: Gzip-compress the backup (`.sql.gz`).
* `--sqlite`: Also generate an offline SQLite database snapshot (`.db`).
* `--keep <N>`: Number of recent backups to retain (default: 10).
