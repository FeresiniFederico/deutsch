#!/usr/bin/env python3
"""Seed loader for lesson chapters/exercises (migration 0017).

Content lives in db/seeds/lessons.json (source of truth) and is
upserted into Oracle by slug (MERGE, idempotent, safe to re-run):
content changes reach users without a deploy. Positions use
10-step gaps (10, 20, 30...) so new chapters/exercises can be
inserted between existing ones (15, 25...) without renumbering.

Run manually as ADMIN after applying migration 0017:

    ORACLE_DB_USER=ADMIN ORACLE_DB_PASSWORD=... \
    ORACLE_DB_DSN=deutschdb_tp ORACLE_WALLET_DIR=... \
    ORACLE_WALLET_PASSWORD=... python3 db/seed_lessons.py

Options:
    --validate-only        validate the seed file, touch no DB
    --unpublish-missing    also unpublish DB chapters/exercises
                           absent from the seed (default: keep)
"""
import argparse
import json
import os
import sys

# Load the pure engine by path: importing the services package
# would pull Gemini/Telegram deps the loader does not need.
import importlib.util

_spec = importlib.util.spec_from_file_location(
    "lessons_engine",
    os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "services", "lessons.py"),
)
_engine = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_engine)
seed_chapters = _engine.seed_chapters
validate_seed = _engine.validate_seed

SEED_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "seeds", "lessons.json",
)


def load_seed(path=SEED_PATH):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def connect():
    import oracledb

    kwargs = dict(
        user=os.environ["ORACLE_DB_USER"],
        password=os.environ["ORACLE_DB_PASSWORD"],
        dsn=os.environ.get("ORACLE_DB_DSN", "deutschdb_tp"),
    )
    wallet = os.environ.get("ORACLE_WALLET_DIR")
    if wallet:
        kwargs["config_dir"] = wallet
        kwargs["wallet_location"] = wallet
        if os.environ.get("ORACLE_WALLET_PASSWORD"):
            kwargs["wallet_password"] = os.environ[
                "ORACLE_WALLET_PASSWORD"]
    return oracledb.connect(**kwargs)


def _text(value):
    read = getattr(value, "read", None)
    return read() if callable(read) else (value or "")


def _park_missing_chapters(cur, chapters):
    """Unpublish DB chapters absent from the seed, freeing positions.

    Must run before any chapter upsert: UQ_LCH_LEVEL_POS is unique
    on (level_code, position) regardless of is_published, so a new
    seed chapter reusing a removed placeholder's position collides
    unless the placeholder moves first. Parked chapters get
    position = 100000 + chapter_id: unique per level, far above
    seed positions (10-step gaps), and positive as required by
    the ck_lch_position CHECK (position > 0) -- a negative park
    value would violate it.
    """
    keep = {(c["level_code"], c["slug"]) for c in chapters}
    cur.execute(
        "SELECT chapter_id, level_code, slug FROM lesson_chapters")
    for chapter_id, level, slug in cur.fetchall():
        if (level, slug) not in keep:
            cur.execute(
                "UPDATE lesson_chapters SET is_published = 0, "
                "position = :parked, updated_at = SYSTIMESTAMP "
                "WHERE chapter_id = :chapter_id",
                {"parked": 100000 + int(chapter_id),
                 "chapter_id": int(chapter_id)},
            )


def apply_seed(conn, data, unpublish_missing=False):
    """Upserts seed chapters/exercises; returns (chapters, exercises)."""
    cur = conn.cursor()
    chapters = seed_chapters(data)
    if unpublish_missing:
        _park_missing_chapters(cur, chapters)
    chapter_count = exercise_count = 0
    for chapter in chapters:
        level = chapter["level_code"]
        # The level bind is named lvl, never level: LEVEL is
        # an Oracle reserved word (ORA-01745 as a bind name).
        # Chapters FK to context_levels; ensure the level row
        # exists (B2+ word lists may not be seeded yet). The TBD
        # placeholder makes get_context use its built-in fallback.
        cur.execute(
            "INSERT INTO context_levels (level_code, context_text) "
            "SELECT :lvl, 'TBD: word list to be authored.' "
            "FROM dual WHERE NOT EXISTS "
            "(SELECT 1 FROM context_levels "
            "WHERE level_code = :lvl)",
            {"lvl": level},
        )
        cur.execute(
            "SELECT chapter_id, position, title_it, content "
            "FROM lesson_chapters "
            "WHERE level_code = :lvl AND slug = :slug",
            {"lvl": level, "slug": chapter["slug"]},
        )
        row = cur.fetchone()
        changed = row is None or (
            int(row[1]) != chapter["position"]
            or _text(row[2]) != chapter["title_it"]
            or _text(row[3]) != chapter["content"]
        )
        cur.execute(
            "MERGE INTO lesson_chapters c USING "
            "(SELECT :lvl AS level_code, :slug AS slug FROM dual) s "
            "ON (c.level_code = s.level_code AND c.slug = s.slug) "
            "WHEN MATCHED THEN UPDATE SET "
            "c.position = :position, c.title_it = :title_it, "
            "c.content = :content, c.is_published = 1, "
            "c.content_version = c.content_version + :bump, "
            "c.updated_at = SYSTIMESTAMP "
            "WHEN NOT MATCHED THEN INSERT "
            "(level_code, slug, position, title_it, content) "
            "VALUES (:lvl, :slug, :position, :title_it, :content)",
            {"lvl": level, "slug": chapter["slug"],
             "position": chapter["position"],
             "title_it": chapter["title_it"],
             "content": chapter["content"],
             "bump": 1 if changed and row is not None else 0},
        )
        cur.execute(
            "SELECT chapter_id FROM lesson_chapters "
            "WHERE level_code = :lvl AND slug = :slug",
            {"lvl": level, "slug": chapter["slug"]},
        )
        chapter_id = int(cur.fetchone()[0])
        chapter_count += 1
        seed_slugs = []
        for exercise in chapter.get("exercises", []):
            seed_slugs.append(exercise["slug"])
            cur.execute(
                "MERGE INTO lesson_exercises e USING "
                "(SELECT :chapter_id AS chapter_id, "
                ":slug AS slug FROM dual) s "
                "ON (e.chapter_id = s.chapter_id AND e.slug = s.slug) "
                "WHEN MATCHED THEN UPDATE SET "
                "e.position = :position, "
                "e.exercise_type = :exercise_type, "
                "e.prompt = :prompt, e.payload = :payload, "
                "e.explanation_it = :explanation_it, "
                "e.is_published = 1, e.updated_at = SYSTIMESTAMP "
                "WHEN NOT MATCHED THEN INSERT "
                "(chapter_id, slug, position, exercise_type, "
                "prompt, payload, explanation_it) VALUES "
                "(:chapter_id, :slug, :position, :exercise_type, "
                ":prompt, :payload, :explanation_it)",
                {"chapter_id": chapter_id, "slug": exercise["slug"],
                 "position": exercise["position"],
                 "exercise_type": exercise["exercise_type"],
                 "prompt": exercise["prompt"],
                 "payload": json.dumps(
                     exercise["payload"], ensure_ascii=False),
                 "explanation_it": exercise.get("explanation_it")},
            )
            exercise_count += 1
        if unpublish_missing and seed_slugs:
            binds = {f"s{i}": slug for i, slug in enumerate(seed_slugs)}
            placeholders = ", ".join(f":{k}" for k in binds)
            cur.execute(
                "UPDATE lesson_exercises SET is_published = 0 "
                f"WHERE chapter_id = :chapter_id "
                f"AND slug NOT IN ({placeholders})",
                {"chapter_id": chapter_id, **binds},
            )
    conn.commit()
    return chapter_count, exercise_count


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--unpublish-missing", action="store_true")
    parser.add_argument("--seed", default=SEED_PATH)
    args = parser.parse_args(argv)
    data = load_seed(args.seed)
    errors = validate_seed(data)
    if errors:
        for error in errors:
            print(f"seed error: {error}", file=sys.stderr)
        return 1
    chapters = seed_chapters(data)
    exercises = sum(len(c.get("exercises", [])) for c in chapters)
    print(f"seed valid: {len(chapters)} chapters, "
          f"{exercises} exercises")
    if args.validate_only:
        return 0
    conn = connect()
    try:
        done_chapters, done_exercises = apply_seed(
            conn, data, unpublish_missing=args.unpublish_missing)
    finally:
        conn.close()
    print(f"seeded {done_chapters} chapters, "
          f"{done_exercises} exercises")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
