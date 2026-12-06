#!/usr/bin/env python3
"""Ingest ``submissions/*.json`` into the central ``index.db``.

Submission policy
-----------------
* A submission must contain a safe package name and an allowed repository URL.
* A new name is inserted with the same schema the client uses, including
  ``normalized_url`` and its index.
* A same-name/same-normalized-URL resubmission updates the description.  It is
  the only accepted form of overwrite.
* A same-name/different-URL submission is rejected and left in place for a
  maintainer to correct.
* A different-name/same-normalized-URL submission is rejected and left in place.
* A JSON file is deleted only after it has been ingested or recognized as the
  exact duplicate described above.  Invalid submissions remain visible.
"""
import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from anvil import (  # noqa: E402  (path setup must precede this import)
    RepoIndex,
    ValidationError,
    validate_package_name,
    validate_repo_url,
)

# Paths
SUBMISSIONS_DIR = REPO_ROOT / "submissions"
DB_PATH = REPO_ROOT / "index.db"


def init_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    """Ensure the database exists with the schema the client expects."""
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS repositories
                 (name text PRIMARY KEY, url text, normalized_url text, description text)''')
    columns = [row[1] for row in c.execute("PRAGMA table_info(repositories)").fetchall()]
    if 'normalized_url' not in columns:
        c.execute("ALTER TABLE repositories ADD COLUMN normalized_url text")
        for name, url in c.execute("SELECT name, url FROM repositories").fetchall():
            c.execute(
                "UPDATE repositories SET normalized_url=? WHERE name=?",
                (RepoIndex.normalize_url(url) if url else None, name),
            )
    c.execute("CREATE INDEX IF NOT EXISTS idx_repositories_normalized_url ON repositories(normalized_url)")
    conn.commit()
    return conn


def validate_submission(data: Any) -> Tuple[str, str, str, str]:
    """Return (name, url, description, normalized_url) or raise ValidationError."""
    if not isinstance(data, dict):
        raise ValidationError("submission must be a JSON object")
    name = validate_package_name(data.get("name"))
    url = validate_repo_url(data.get("url"))
    description = data.get("description", "No description")
    if not isinstance(description, str):
        description = str(description)
    normalized = RepoIndex.normalize_url(url)
    if not normalized:
        raise ValidationError("URL could not be normalized")
    return name, url, description, normalized


def _remove_submission(file_path: Path) -> bool:
    try:
        os.remove(file_path)
        return True
    except OSError as e:
        print(f"Warning: ingested {file_path.name} but could not remove it: {e}")
        return False


def process_submissions(
    submissions_dir: Path = SUBMISSIONS_DIR,
    db_path: Path = DB_PATH,
    delete_processed: bool = True,
) -> int:
    """Process submission JSON files and return the number of successful ingestions."""
    if not submissions_dir.exists():
        print("No submissions directory found.")
        return 0

    # Always initialize/migrate the database, even when there are no new files.
    conn = init_db(db_path)
    c = conn.cursor()

    json_files = sorted(submissions_dir.glob("*.json"))
    if not json_files:
        print("No new submissions to process.")
        conn.close()
        return 0

    processed_count = 0

    print(f"Found {len(json_files)} submissions.")

    for file_path in json_files:
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except json.JSONDecodeError:
            print(f"Invalid submission {file_path.name}: not valid JSON. Leaving it in place.")
            continue
        except OSError as e:
            print(f"Invalid submission {file_path.name}: {e}. Leaving it in place.")
            continue

        try:
            name, url, desc, normalized = validate_submission(data)
        except ValidationError as e:
            print(f"Invalid submission {file_path.name}: {e}. Leaving it in place.")
            continue

        existing = c.execute(
            "SELECT url, normalized_url FROM repositories WHERE name=?", (name,)
        ).fetchone()
        if existing:
            existing_url, existing_norm = existing
            existing_normalized = existing_norm or RepoIndex.normalize_url(existing_url)
            if existing_normalized != normalized:
                print(
                    f"Rejecting {file_path.name}: package '{name}' already exists with a "
                    f"different URL ({existing_url}). Leaving it in place."
                )
                continue
            c.execute("UPDATE repositories SET description=? WHERE name=?", (desc, name))
            conn.commit()
            print(f"Updated description for existing package '{name}'.")
            if delete_processed:
                _remove_submission(file_path)
            processed_count += 1
            continue

        duplicate = c.execute(
            "SELECT name FROM repositories WHERE normalized_url=? AND name<>?",
            (normalized, name),
        ).fetchone()
        if duplicate:
            print(
                f"Rejecting {file_path.name}: URL already belongs to package "
                f"'{duplicate[0]}'. Leaving it in place."
            )
            continue

        print(f"Processing '{name}'...")
        c.execute(
            "INSERT INTO repositories (name, url, normalized_url, description) VALUES (?, ?, ?, ?)",
            (name, url, normalized, desc),
        )
        conn.commit()
        if delete_processed:
            _remove_submission(file_path)
        processed_count += 1

    conn.close()
    print(f"Successfully processed {processed_count} submissions.")
    return processed_count


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest Anvil submission JSON files")
    parser.add_argument("--submissions-dir", type=Path, default=SUBMISSIONS_DIR)
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--no-delete", action="store_true", help="Keep JSON files after ingestion")
    args = parser.parse_args()
    process_submissions(
        submissions_dir=args.submissions_dir,
        db_path=args.db,
        delete_processed=not args.no_delete,
    )


if __name__ == "__main__":
    main()
