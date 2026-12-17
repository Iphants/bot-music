from __future__ import annotations
import difflib
import os
import re
from . import db

AUDIO_EXTS = (".flac", ".mp3", ".wav", ".m4a")


def _build_fts_query(query: str) -> str:
    tokens = re.findall(r"\w+", query, flags=re.UNICODE)
    if not tokens:
        return ""
    return " ".join(f'"{t}"*' for t in tokens)


def semua_lagu() -> list[str]:
    try:
        db.init_db()
        conn = db.get_connection()
        try:
            rows = conn.execute(
                "SELECT path FROM tracks WHERE is_error = 0"
            ).fetchall()
            return [row["path"] for row in rows]
        finally:
            conn.close()
    except Exception as e:
        print(f"error baca daftar lagu dari DB: {e}")
        return []


def hitung_total_lagu() -> int:
    try:
        db.init_db()
        conn = db.get_connection()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM tracks WHERE is_error = 0"
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return 0


def ambil_metadata_db(file_rel_path: str) -> dict | None:
    try:
        rel_norm = str(file_rel_path).replace("\\", "/")
        conn = db.get_connection()
        try:
            row = conn.execute(
                """
                SELECT title, artist, album, duration
                FROM tracks
                WHERE path = ? AND is_error = 0
                """,
                (rel_norm,),
            ).fetchone()
            if not row:
                return None
            return {
                "title": row["title"] or "Unknown",
                "artist": row["artist"] or "Unknown",
                "album": row["album"] or "Unknown",
                "duration": int(row["duration"] or 0),
            }
        finally:
            conn.close()
    except Exception:
        return None


def cari_lagu(query: str, limit: int = 10) -> list[str]:
    try:
        q = (query or "").strip()
        if not q:
            return []

        db.init_db()
        conn = db.get_connection()
        try:
            q_lower = q.lower().replace("\\", "/")

            # 1. Exact path / filename match
            exact_rows = conn.execute(
                """
                SELECT path FROM tracks
                WHERE is_error = 0
                  AND (LOWER(path) = ? OR LOWER(path) LIKE ?)
                LIMIT ?
                """,
                (q_lower, f"%/{q_lower}", limit),
            ).fetchall()
            if exact_rows:
                return [r["path"] for r in exact_rows]

            # 2. FTS5 prefix search (title, artist, album, path)
            fts_q = _build_fts_query(q)
            if fts_q:
                try:
                    fts_rows = conn.execute(
                        """
                        SELECT t.path
                        FROM tracks_fts f
                        JOIN tracks t ON t.rowid = f.rowid
                        WHERE tracks_fts MATCH ? AND t.is_error = 0
                        ORDER BY bm25(tracks_fts)
                        LIMIT ?
                        """,
                        (fts_q, limit),
                    ).fetchall()
                    if fts_rows:
                        return [r["path"] for r in fts_rows]
                except Exception as fts_err:
                    print(f"[FTS5 WARN] query={fts_q!r} err={fts_err}")

            # 3. Substring LIKE fallback (berguna untuk potongan kata / CJK / simbol)
            like_pat = f"%{q_lower}%"
            like_rows = conn.execute(
                """
                SELECT path FROM tracks
                WHERE is_error = 0
                  AND (
                      LOWER(path) LIKE ?
                      OR LOWER(COALESCE(title, '')) LIKE ?
                      OR LOWER(COALESCE(artist, '')) LIKE ?
                  )
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, limit),
            ).fetchall()
            if like_rows:
                return [r["path"] for r in like_rows]

            # 4. Fuzzy fallback (difflib)
            all_rows = conn.execute(
                "SELECT path, title FROM tracks WHERE is_error = 0"
            ).fetchall()
            key_to_paths: dict[str, list[str]] = {}
            for r in all_rows:
                p = r["path"]
                base = os.path.basename(p).lower()
                key_to_paths.setdefault(base, []).append(p)
                if r["title"]:
                    key_to_paths.setdefault(r["title"].lower(), []).append(p)

            fuzzy_keys = difflib.get_close_matches(
                q_lower, list(key_to_paths.keys()), n=20, cutoff=0.65
            )
            out: list[str] = []
            seen: set[str] = set()
            for k in fuzzy_keys:
                for p in key_to_paths.get(k, []):
                    if p not in seen:
                        seen.add(p)
                        out.append(p)
                    if len(out) >= limit:
                        return out
            return out
        finally:
            conn.close()
    except Exception as e:
        print(f"error jir ngebaca direktori nya: {e}")
        return []


def cari_file_cocok(nama_file: str) -> str | None:
    try:
        raw = (nama_file or "").strip()
        if not raw:
            return None

        db.init_db()
        conn = db.get_connection()
        try:
            qnorm = raw.lower().replace("\\", "/")

            # Exact path atau filename
            row = conn.execute(
                """
                SELECT path FROM tracks
                WHERE is_error = 0
                  AND (LOWER(path) = ? OR LOWER(path) LIKE ?)
                LIMIT 1
                """,
                (qnorm, f"%/{qnorm}"),
            ).fetchone()
            if row:
                return row["path"]

            # Coba tambah ekstensi kalau belum ada
            if not any(qnorm.endswith(ext) for ext in AUDIO_EXTS):
                for ext in AUDIO_EXTS:
                    cand = qnorm + ext
                    row = conn.execute(
                        """
                        SELECT path FROM tracks
                        WHERE is_error = 0
                          AND (LOWER(path) = ? OR LOWER(path) LIKE ?)
                        LIMIT 1
                        """,
                        (cand, f"%/{cand}"),
                    ).fetchone()
                    if row:
                        return row["path"]
        finally:
            conn.close()

        hasil = cari_lagu(raw, limit=1)
        return hasil[0] if hasil else None
    except Exception as e:
        print(f"Error nyari file nya jir: {e}")
        return None
