from __future__ import annotations
import os
import re
import sqlite3
import unicodedata
from pathlib import Path
from . import config

DB_PATH: Path = config.DATA_DIR / "music_index.db"

_PUNCT_RE = re.compile(r"[^\w\s]+", flags=re.UNICODE)
_SPACE_RE = re.compile(r"\s+", flags=re.UNICODE)


def norm_text(text: str | None) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).casefold()
    s = s.replace("_", " ")
    s = _PUNCT_RE.sub(" ", s)
    return _SPACE_RE.sub(" ", s).strip()


def make_search_fields(
    path: str, title: str | None, artist: str | None, album: str | None
) -> tuple[str, str, str, str, str]:
    fname = os.path.splitext(os.path.basename(path))[0]
    t_norm = norm_text(title or fname)
    a_norm = norm_text(artist or "")
    al_norm = norm_text(album or "")
    # full_norm: title + artist + fname (album dipisah agar tidak mendistorsi skor fuzzy judul)
    f_norm = norm_text(" ".join(p for p in (title, artist, fname) if p))
    compact = norm_text(" ".join(p for p in (title, artist, album, fname) if p)).replace(" ", "")
    return t_norm, a_norm, al_norm, f_norm, compact


def compute_base_priority(
    path: str, bitrate: int = 0, has_cover: bool = False
) -> int:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".flac":
        score = 100
    elif ext in (".opus", ".m4a", ".wav"):
        score = 50
    elif ext == ".mp3":
        score = 10
    else:
        score = 0

    if bitrate and bitrate > 0:
        score += int(bitrate) // 1000
    if has_cover:
        score += 10
    return score


def recompute_priority_scores(conn: sqlite3.Connection) -> None:
    """Hitung ulang priority_score = base_priority + bonus album utama (+30 jika >= 5 track & bukan various artists)."""
    conn.execute(
        """
        UPDATE tracks
        SET priority_score = COALESCE(base_priority, 0) + CASE
            WHEN is_error = 0
             AND album_norm != ''
             AND artist_norm != ''
             AND artist_norm != 'various artists'
             AND (album_norm, artist_norm) IN (
                 SELECT album_norm, artist_norm
                 FROM tracks
                 WHERE is_error = 0
                   AND album_norm != ''
                   AND artist_norm != ''
                   AND artist_norm != 'various artists'
                 GROUP BY album_norm, artist_norm
                 HAVING COUNT(*) >= 5
             )
            THEN 30
            ELSE 0
        END
        """
    )


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def init_db(db_path: Path | None = None) -> None:
    conn = get_connection(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tracks (
                path TEXT PRIMARY KEY,
                mtime REAL NOT NULL,
                size INTEGER NOT NULL,
                title TEXT,
                artist TEXT,
                album TEXT,
                duration INTEGER DEFAULT 0,
                is_error INTEGER DEFAULT 0,
                title_norm TEXT DEFAULT '',
                artist_norm TEXT DEFAULT '',
                album_norm TEXT DEFAULT '',
                full_norm TEXT DEFAULT '',
                compact TEXT DEFAULT '',
                base_priority INTEGER DEFAULT 0,
                priority_score INTEGER DEFAULT 0
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(
                title,
                artist,
                album,
                path,
                content='tracks',
                content_rowid='rowid'
            );
            """
        )

        # Migrasi otomatis untuk DB lama
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(tracks)").fetchall()
        }
        migrated = False
        new_cols = {
            "title_norm": "TEXT DEFAULT ''",
            "artist_norm": "TEXT DEFAULT ''",
            "album_norm": "TEXT DEFAULT ''",
            "full_norm": "TEXT DEFAULT ''",
            "compact": "TEXT DEFAULT ''",
            "base_priority": "INTEGER DEFAULT 0",
            "priority_score": "INTEGER DEFAULT 0",
        }
        for col, col_def in new_cols.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE tracks ADD COLUMN {col} {col_def}")
                migrated = True

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_compact ON tracks(compact)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_album_artist ON tracks(album_norm, artist_norm)"
        )

        if migrated:
            backfill_normalized(conn)

        conn.commit()
    finally:
        conn.close()


def backfill_normalized(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT rowid, path, title, artist, album, base_priority FROM tracks"
    ).fetchall()
    if not rows:
        return 0
    updates = []
    for r in rows:
        t_norm, a_norm, al_norm, f_norm, compact = make_search_fields(
            r["path"], r["title"], r["artist"], r["album"]
        )
        base_prio = r["base_priority"] or compute_base_priority(r["path"])
        updates.append((t_norm, a_norm, al_norm, f_norm, compact, base_prio, r["rowid"]))
    conn.executemany(
        """
        UPDATE tracks
        SET title_norm = ?, artist_norm = ?, album_norm = ?,
            full_norm = ?, compact = ?, base_priority = ?
        WHERE rowid = ?
        """,
        updates,
    )
    recompute_priority_scores(conn)
    conn.commit()
    return len(updates)
