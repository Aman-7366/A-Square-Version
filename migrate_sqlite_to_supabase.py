"""
One-time A SQUARE SQLite -> Supabase PostgreSQL migration.

Run after executing supabase_schema.sql in Supabase SQL Editor:
    PowerShell:
      $env:SUPABASE_DB_URL = "postgresql://..."
      python migrate_sqlite_to_supabase.py --sqlite .\a_square.db

The script copies every column from the eight existing SQLite tables, preserves primary
keys, uses ON CONFLICT upserts (safe to rerun), and resets identity sequences.
It never deletes rows from either database.
"""
import argparse
import os
import sqlite3
import sys

import psycopg2
from psycopg2 import sql


TABLES = [
    "products",
    "orders",
    "subscribers",
    "carts",
    "wishlist",
    "coupons",
    "site_content",
    "messages",
]


def sqlite_table_info(sqlite_conn, table):
    rows = sqlite_conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    if not rows:
        raise RuntimeError(f"SQLite table {table!r} does not exist.")
    columns = [r[1] for r in rows]
    pk_columns = [r[1] for r in sorted((r for r in rows if r[5]), key=lambda x: x[5])]
    if not pk_columns:
        raise RuntimeError(f"Table {table!r} has no primary key; refusing unsafe import.")
    return columns, pk_columns


def migrate(sqlite_path, database_url):
    if not os.path.isfile(sqlite_path):
        raise FileNotFoundError(f"SQLite database not found: {sqlite_path}")

    src = sqlite3.connect(sqlite_path)
    src.row_factory = sqlite3.Row
    dst = psycopg2.connect(database_url, sslmode="require", connect_timeout=15)
    dst.autocommit = False

    try:
        summary = []
        with dst.cursor() as cur:
            for table in TABLES:
                columns, pk_columns = sqlite_table_info(src, table)
                rows = src.execute(f'SELECT * FROM "{table}"').fetchall()

                col_sql = sql.SQL(", ").join(map(sql.Identifier, columns))
                placeholders = sql.SQL(", ").join(sql.Placeholder() for _ in columns)
                conflict_cols = sql.SQL(", ").join(map(sql.Identifier, pk_columns))
                non_pk = [c for c in columns if c not in pk_columns]

                statement = sql.SQL("INSERT INTO public.{} ({}) VALUES ({})").format(
                    sql.Identifier(table), col_sql, placeholders
                )
                if non_pk:
                    assignments = sql.SQL(", ").join(
                        sql.SQL("{} = EXCLUDED.{}").format(sql.Identifier(c), sql.Identifier(c))
                        for c in non_pk
                    )
                    statement += sql.SQL(" ON CONFLICT ({}) DO UPDATE SET {}").format(
                        conflict_cols, assignments
                    )
                else:
                    statement += sql.SQL(" ON CONFLICT ({}) DO NOTHING").format(conflict_cols)

                if rows:
                    values = [tuple(row[c] for c in columns) for row in rows]
                    cur.executemany(statement.as_string(dst), values)

                cur.execute(
                    sql.SQL("SELECT COUNT(*) FROM public.{}").format(sql.Identifier(table))
                )
                target_count = cur.fetchone()[0]
                summary.append((table, len(rows), target_count))

            # Preserve the next generated IDs after importing explicit SQLite IDs.
            for table, col in (("products", "id"), ("messages", "id")):
                cur.execute(
                    sql.SQL("""
                        SELECT setval(
                            pg_get_serial_sequence(%s, %s),
                            COALESCE(MAX({}), 1),
                            MAX({}) IS NOT NULL
                        )
                        FROM public.{}
                    """).format(sql.Identifier(col), sql.Identifier(col), sql.Identifier(table)),
                    (f"public.{table}", col),
                )

        dst.commit()
        print("\nMigration committed. Counts:")
        print(f"{'TABLE':<18} {'SOURCE SQLITE':>14} {'TARGET POSTGRES':>16}")
        print("-" * 52)
        for table, source_count, target_count in summary:
            print(f"{table:<18} {source_count:>14} {target_count:>16}")
        mismatches = [(t, s, d) for t, s, d in summary if s != d]
        if mismatches:
            print("\nWARNING: source and target counts differ. Check whether the target already")
            print("contained extra rows before migration. No source data was deleted.")
            return 2
        print("\nAll table row counts match.")
        return 0
    except Exception:
        dst.rollback()
        raise
    finally:
        src.close()
        dst.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sqlite", default="a_square.db", help="Path to source SQLite DB")
    args = parser.parse_args()
    database_url = os.getenv("SUPABASE_DB_URL", "").strip()
    if not database_url:
        print("Set SUPABASE_DB_URL in your terminal environment first.", file=sys.stderr)
        return 1
    return migrate(args.sqlite, database_url)


if __name__ == "__main__":
    raise SystemExit(main())
