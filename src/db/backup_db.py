# CLI utility for backing up and restoring the Neon PostgreSQL database.

import argparse
import datetime
import enum
import gzip
import json
import os
import sys
import time
from typing import Dict, List, Optional, Tuple
from sqlalchemy import create_engine, select, text
from sqlalchemy.schema import CreateTable

sys.path[0] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

from core.logger_config import logger
from db.db_utils import create_db_engine, get_database_url, mask_db_url
from db.models import Base, TABLE_MODELS, TABLE_PK_MAP


def format_sql_literal(val) -> str:
    # Format and escape Python value for PostgreSQL literal insertion.
    if val is None: return "NULL"
    if isinstance(val, enum.Enum): val = val.value
    if isinstance(val, bool): return "TRUE" if val else "FALSE"
    if isinstance(val, (int, float)): return str(val)
    if isinstance(val, (list, dict)):
        escaped_json = json.dumps(val, ensure_ascii=False).replace("'", "''")
        return f"'{escaped_json}'::jsonb"
    if isinstance(val, (datetime.datetime, datetime.date)): return f"'{val.isoformat()}'"
    escaped = str(val).replace("'", "''")
    return f"'{escaped}'"


def prune_old_backups(output_dir: str, keep_count: int) -> None:
    # Delete oldest backup files when total count exceeds keep_count.
    if keep_count <= 0 or not os.path.exists(output_dir): return
    backup_files = [
        os.path.join(output_dir, f)
        for f in os.listdir(output_dir)
        if f.startswith("foreign_cards_") and (f.endswith(".sql") or f.endswith(".sql.gz") or f.endswith(".db"))
    ]
    backup_files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    if len(backup_files) > keep_count:
        files_to_remove = backup_files[keep_count:]
        logger.info(f"Pruning {len(files_to_remove)} old backup file(s) (keeping latest {keep_count})...")
        for file_path in files_to_remove:
            try:
                os.remove(file_path)
                logger.info(f"Deleted old backup: {os.path.basename(file_path)}")
            except OSError as e:
                logger.warning(f"Could not delete old backup {file_path}: {e}")


def export_to_sqlite(tables_data: Dict[str, Tuple[List[str], List[dict]]], sqlite_path: str) -> None:
    # Export fetched table data into an offline SQLite database snapshot for local analysis.
    logger.info(f"Generating offline SQLite snapshot: {sqlite_path}")
    if os.path.exists(sqlite_path): os.remove(sqlite_path)
    sqlite_engine = create_engine(f"sqlite:///{sqlite_path}")
    Base.metadata.create_all(sqlite_engine)
    with sqlite_engine.begin() as conn:
        for model in TABLE_MODELS:
            table_name = model.__table__.name
            _, rows = tables_data.get(table_name, ([], []))
            if rows:
                conn.execute(model.__table__.insert(), rows)
                logger.debug(f"Inserted {len(rows)} rows into SQLite table '{table_name}'")
    file_size_kb = os.path.getsize(sqlite_path) / 1024
    logger.info(f"Offline SQLite snapshot created successfully ({file_size_kb:.2f} KB)")


def create_backup(
    url: str,
    output_dir: str,
    custom_filename: Optional[str] = None,
    compress: bool = False,
    to_sqlite: bool = False,
    keep: int = 10,
) -> str:
    # Extract data from Neon database and write timestamped backup files.
    start_time = time.time()
    masked_url = mask_db_url(url)
    logger.info(f"Starting backup from database: {masked_url}")
    os.makedirs(output_dir, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    engine = create_db_engine(url)

    tables_data: Dict[str, Tuple[List[str], List[dict]]] = {}
    table_stats: Dict[str, int] = {}
    total_rows = 0

    with engine.connect() as conn:
        db_version = conn.execute(text("SELECT version()")).scalar()
        logger.info(f"Connected to PostgreSQL: {db_version.split(',')[0] if db_version else 'PostgreSQL'}")
        for model in TABLE_MODELS:
            table = model.__table__
            table_name = table.name
            cols = [c.name for c in table.columns]
            rows = [dict(r) for r in conn.execute(select(table)).mappings().all()]
            tables_data[table_name] = (cols, rows)
            table_stats[table_name] = len(rows)
            total_rows += len(rows)
            logger.info(f"Extracted table '{table_name}': {len(rows)} rows")

    sql_lines: List[str] = [
        "-- ========================================================",
        "-- ForeignCards Neon PostgreSQL Database Backup",
        f"-- Created: {datetime.datetime.now(datetime.timezone.utc).isoformat()}",
        f"-- Database URL: {masked_url}",
        f"-- Total Tables: {len(TABLE_MODELS)}",
        f"-- Total Rows: {total_rows}",
        "-- Table breakdown:",
        *[f"--   * {t_name}: {count} rows" for t_name, count in table_stats.items()],
        "-- ========================================================\n",
        "BEGIN;\n",
        "SET CONSTRAINTS ALL DEFERRED;\n",
        "-- Schema definitions",
    ]
    for model in TABLE_MODELS:
        table_ddl = str(CreateTable(model.__table__).compile(engine)).strip()
        sql_lines.append(table_ddl.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1) + ";\n")

    sql_lines.append("-- Data records")
    batch_size = 200
    for model in TABLE_MODELS:
        table_name = model.__table__.name
        cols, rows = tables_data[table_name]
        if not rows:
            sql_lines.append(f"-- Table '{table_name}' has 0 rows\n")
            continue
        sql_lines.append(f"-- Table '{table_name}' ({len(rows)} rows)")
        col_list_str = ", ".join(cols)
        for i in range(0, len(rows), batch_size):
            batch = rows[i : i + batch_size]
            value_rows = [f"  ({', '.join(format_sql_literal(r.get(c)) for c in cols)})" for r in batch]
            sql_lines.append(f"INSERT INTO {table_name} ({col_list_str}) VALUES\n" + ",\n".join(value_rows) + ";")
        sql_lines.append("")

    sql_lines.append("-- Sequence synchronization")
    for table_name, pk_col in TABLE_PK_MAP.items():
        if table_name == "users": continue
        sql_lines.append(
            f"SELECT setval(pg_get_serial_sequence('{table_name}', '{pk_col}'), "
            f"COALESCE((SELECT MAX({pk_col}) FROM {table_name}), 1), true);"
        )
    sql_lines.append("\nCOMMIT;\n")
    full_sql_text = "\n".join(sql_lines)

    ext = ".sql.gz" if compress else ".sql"
    base_name = custom_filename or f"foreign_cards_backup_{timestamp}{ext}"
    target_path = os.path.join(output_dir, base_name) if not os.path.isabs(base_name) else base_name

    logger.info(f"Writing SQL backup to {target_path}...")
    if compress:
        with gzip.open(target_path, "wt", encoding="utf-8") as f: f.write(full_sql_text)
    else:
        with open(target_path, "w", encoding="utf-8") as f: f.write(full_sql_text)

    file_size_kb = os.path.getsize(target_path) / 1024
    elapsed = time.time() - start_time
    logger.info(f"Backup file successfully generated: {target_path} ({file_size_kb:.2f} KB) in {elapsed:.2f}s")

    if to_sqlite:
        sqlite_path = os.path.join(output_dir, f"foreign_cards_snapshot_{timestamp}.db")
        export_to_sqlite(tables_data, sqlite_path)

    prune_old_backups(output_dir, keep)

    print("\n================ BACKUP SUMMARY ================")
    print("Status:       SUCCESS")
    print(f"Destination:  {os.path.abspath(target_path)}")
    print(f"Size:         {file_size_kb:.2f} KB")
    print(f"Total Rows:   {total_rows}")
    print(f"Duration:     {elapsed:.2f} seconds")
    for t_name, count in table_stats.items():
        print(f"  - {t_name:18}: {count} rows")
    print("================================================\n")
    return target_path


def restore_backup(url: str, backup_file: str) -> None:
    # Restore database tables and data from a backup SQL or SQL.GZ file.
    masked_url = mask_db_url(url)
    logger.info(f"Starting database restore from {backup_file} into {masked_url}...")
    if not os.path.exists(backup_file): raise FileNotFoundError(f"Backup file not found: {backup_file}")
    if backup_file.endswith(".gz"):
        with gzip.open(backup_file, "rt", encoding="utf-8") as f: sql_content = f.read()
    else:
        with open(backup_file, "r", encoding="utf-8") as f: sql_content = f.read()

    engine = create_db_engine(url)
    with engine.begin() as conn:
        logger.info("Executing backup SQL statements...")
        conn.connection.cursor().execute(sql_content)
    with engine.connect() as conn:
        for model in TABLE_MODELS:
            count = conn.execute(text(f"SELECT COUNT(*) FROM {model.__table__.name}")).scalar()
            logger.info(f"  * {model.__table__.name}: {count} rows")
    print(f"\nDatabase successfully restored from {backup_file}!\n")


def main() -> None:
    # CLI entrypoint for database backup and restore operations.
    parser = argparse.ArgumentParser(description="Backup or restore ForeignCards Neon PostgreSQL database.")
    parser.add_argument("--url", default=None, help="Database connection URL (defaults to FOREIGN_CARDS_DB_URL)")
    parser.add_argument("--output-dir", default="backups", help="Directory where backup files are saved (default: backups)")
    parser.add_argument("--output", default=None, help="Custom filename or absolute path for the backup file")
    parser.add_argument("--compress", action="store_true", help="Gzip-compress the SQL backup (.sql.gz)")
    parser.add_argument("--sqlite", action="store_true", help="Also generate a synchronized offline SQLite database snapshot")
    parser.add_argument("--keep", type=int, default=10, help="Number of recent backup files to keep (default: 10)")
    parser.add_argument("--restore", default=None, help="Path to backup file (.sql or .sql.gz) to restore")
    args = parser.parse_args()

    try:
        db_url = args.url or get_database_url("FOREIGN_CARDS_DB_URL")
        if args.restore:
            restore_backup(db_url, args.restore)
        else:
            create_backup(
                url=db_url,
                output_dir=args.output_dir,
                custom_filename=args.output,
                compress=args.compress,
                to_sqlite=args.sqlite,
                keep=args.keep,
            )
    except Exception as e:
        logger.exception(f"Backup/Restore operation failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
