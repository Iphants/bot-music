from __future__ import annotations
import difflib
import os
from . import db

try:
    from rapidfuzz import fuzz as _rf_fuzz
    from rapidfuzz import process as _rf_process
except ImportError:
    _rf_fuzz = None
    _rf_process = None

AUDIO_EXTS = (".flac", ".mp3", ".wav", ".m4a")
DEDUPE_DUR_TOLERANCE = 3  # detik

# In-memory cache untuk kandidat fuzzy (otomatis refresh kalau mtime DB berubah)
_fuzzy_cache_mtime: float = -1.0
_fuzzy_paths: list[str] = []
_fuzzy_title_norms: list[str] = []
_fuzzy_artist_norms: list[str] = []
_fuzzy_album_norms: list[str] = []
_fuzzy_full_norms: list[str] = []
_fuzzy_durations: list[int] = []
_fuzzy_priorities: list[int] = []


def _tokenize(text: str) -> list[str]:
    norm = db.norm_text(text)
    return norm.split() if norm else []


def _build_fts_query(query: str) -> str:
    tokens = _tokenize(query)
    if not tokens:
        return ""
    return " ".join(f'"{t}"*' for t in tokens)


def _album_bonus(q_tokens: list[str], album_norm: str, title_norm: str) -> float:
    """Kasih bonus hanya kalau ada token query yang memang cocok ke album_norm (bukan cuma judul)."""
    if not q_tokens or not album_norm:
        return 0.0
    album_toks = set(album_norm.split())
    title_toks = set(title_norm.split()) if title_norm else set()
    hits = 0
    for qt in q_tokens:
        if len(qt) < 2:
            continue
        if qt in title_toks:
            continue
        if qt in album_toks or any(at.startswith(qt) for at in album_toks):
            hits += 1
    return 15.0 * hits


def _dedupe_candidates(
    candidates: list[tuple[float, int, str, str, str, int]],
    limit: int,
) -> list[str]:
    """
    candidates: list of (match_score, priority_score, path, title_norm, artist_norm, duration)
    Urutkan berdasarkan (match_score, priority_score) desc, lalu buang duplikat
    dengan (title_norm, artist_norm) sama dan selisih durasi <= 3 detik.
    """
    candidates.sort(key=lambda x: (round(x[0], 1), x[1]), reverse=True)
    accepted_paths: list[str] = []
    accepted_meta: list[tuple[str, str, int]] = []
    seen_paths: set[str] = set()

    for _, _, path, t, a, dur in candidates:
        if path in seen_paths:
            continue
        t_clean = t if t and t != "unknown" else ""
        a_clean = a if a and a != "unknown" else ""

        if t_clean and a_clean:
            is_dup = False
            for at, aa, adur in accepted_meta:
                if t_clean == at and a_clean == aa and abs(dur - adur) <= DEDUPE_DUR_TOLERANCE:
                    is_dup = True
                    break
            if is_dup:
                continue
            accepted_meta.append((t_clean, a_clean, dur))

        seen_paths.add(path)
        accepted_paths.append(path)
        if len(accepted_paths) >= limit:
            break

    return accepted_paths


def _load_fuzzy_candidates(conn):
    global _fuzzy_cache_mtime, _fuzzy_paths, _fuzzy_title_norms
    global _fuzzy_artist_norms, _fuzzy_album_norms, _fuzzy_full_norms
    global _fuzzy_durations, _fuzzy_priorities
    try:
        mtime = os.path.getmtime(db.DB_PATH)
    except OSError:
        mtime = 0.0

    if _fuzzy_paths and mtime == _fuzzy_cache_mtime:
        return (
            _fuzzy_paths,
            _fuzzy_title_norms,
            _fuzzy_artist_norms,
            _fuzzy_album_norms,
            _fuzzy_full_norms,
            _fuzzy_durations,
            _fuzzy_priorities,
        )

    rows = conn.execute(
        """
        SELECT path, title_norm, artist_norm, album_norm, full_norm, duration, priority_score
        FROM tracks
        WHERE is_error = 0
        """
    ).fetchall()
    _fuzzy_paths = [r["path"] for r in rows]
    _fuzzy_title_norms = [r["title_norm"] or "" for r in rows]
    _fuzzy_artist_norms = [r["artist_norm"] or "" for r in rows]
    _fuzzy_album_norms = [r["album_norm"] or "" for r in rows]
    _fuzzy_full_norms = [r["full_norm"] or "" for r in rows]
    _fuzzy_durations = [int(r["duration"] or 0) for r in rows]
    _fuzzy_priorities = [int(r["priority_score"] or 0) for r in rows]
    _fuzzy_cache_mtime = mtime
    return (
        _fuzzy_paths,
        _fuzzy_title_norms,
        _fuzzy_artist_norms,
        _fuzzy_album_norms,
        _fuzzy_full_norms,
        _fuzzy_durations,
        _fuzzy_priorities,
    )


def _fallback_token_score(q_tokens: list[str], cand_norm: str) -> float:
    cand_tokens = cand_norm.split()
    if not cand_tokens or not q_tokens:
        return 0.0
    total = 0.0
    for qt in q_tokens:
        best = 0.0
        for ct in cand_tokens:
            if qt == ct:
                best = 1.0
                break
            if qt in ct or ct in qt:
                ratio = min(len(qt), len(ct)) / max(len(qt), len(ct))
                score = 0.75 + 0.25 * ratio
            else:
                score = difflib.SequenceMatcher(None, qt, ct).ratio()
            if score > best:
                best = score
        total += best
    return (total / len(q_tokens)) * 100.0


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

        internal_limit = max(limit * 3, 30)
        db.init_db()
        conn = db.get_connection()
        try:
            q_lower = q.lower().replace("\\", "/")
            q_norm = db.norm_text(q)
            q_compact = q_norm.replace(" ", "")
            q_tokens = q_norm.split() if q_norm else []

            # 1. Exact path / filename match
            exact_rows = conn.execute(
                """
                SELECT path, title_norm, artist_norm, album_norm, duration, priority_score
                FROM tracks
                WHERE is_error = 0
                  AND (LOWER(path) = ? OR LOWER(path) LIKE ?)
                LIMIT ?
                """,
                (q_lower, f"%/{q_lower}", internal_limit),
            ).fetchall()
            if exact_rows:
                cands = [
                    (
                        100.0 + _album_bonus(q_tokens, r["album_norm"] or "", r["title_norm"] or ""),
                        int(r["priority_score"] or 0),
                        r["path"],
                        r["title_norm"] or "",
                        r["artist_norm"] or "",
                        int(r["duration"] or 0),
                    )
                    for r in exact_rows
                ]
                return _dedupe_candidates(cands, limit)

            # 2. Tahap 1a: FTS5 prefix search (ambil Top-30 dulu, lalu dedupe)
            fts_q = _build_fts_query(q)
            if fts_q:
                try:
                    fts_rows = conn.execute(
                        """
                        SELECT t.path, t.title_norm, t.artist_norm, t.album_norm,
                               t.duration, t.priority_score, bm25(tracks_fts) AS rank_score
                        FROM tracks_fts f
                        JOIN tracks t ON t.rowid = f.rowid
                        WHERE tracks_fts MATCH ? AND t.is_error = 0
                        ORDER BY rank_score ASC, t.priority_score DESC
                        LIMIT ?
                        """,
                        (fts_q, internal_limit),
                    ).fetchall()
                    if fts_rows:
                        cands = []
                        for r in fts_rows:
                            t_norm = r["title_norm"] or ""
                            a_norm = r["artist_norm"] or ""
                            al_norm = r["album_norm"] or ""
                            # bm25 lebih kecil (lebih negatif) = lebih cocok
                            base_score = -float(r["rank_score"] or 0.0)
                            # Judul persis / mulai dengan query dapet dorongan konsisten
                            if q_norm and t_norm == q_norm:
                                base_score += 20.0
                            base_score += _album_bonus(q_tokens, al_norm, t_norm)
                            cands.append(
                                (
                                    base_score,
                                    int(r["priority_score"] or 0),
                                    r["path"],
                                    t_norm,
                                    a_norm,
                                    int(r["duration"] or 0),
                                )
                            )
                        return _dedupe_candidates(cands, limit)
                except Exception as fts_err:
                    print(f"[FTS5 WARN] query={fts_q!r} err={fts_err}")

            # 3. Tahap 1b: Compact match (beresin no_symbol kayak "tomorrowdoor", "morejumpmore")
            if len(q_compact) >= 4:
                compact_rows = conn.execute(
                    """
                    SELECT path, title_norm, artist_norm, album_norm, duration, priority_score
                    FROM tracks
                    WHERE is_error = 0 AND compact LIKE ?
                    ORDER BY LENGTH(title_norm) ASC, priority_score DESC
                    LIMIT ?
                    """,
                    (f"%{q_compact}%", internal_limit),
                ).fetchall()
                if compact_rows:
                    cands = [
                        (
                            100.0 + _album_bonus(q_tokens, r["album_norm"] or "", r["title_norm"] or ""),
                            int(r["priority_score"] or 0),
                            r["path"],
                            r["title_norm"] or "",
                            r["artist_norm"] or "",
                            int(r["duration"] or 0),
                        )
                        for r in compact_rows
                    ]
                    return _dedupe_candidates(cands, limit)

            # 4. Tahap 1c: Tokenized LIKE fallback pada full_norm + album_norm
            if q_tokens:
                where_clauses = " AND ".join(
                    "(full_norm LIKE ? OR album_norm LIKE ?)" for _ in q_tokens
                )
                params = []
                for t in q_tokens:
                    params.extend([f"%{t}%", f"%{t}%"])
                params.append(internal_limit)
                like_rows = conn.execute(
                    f"""
                    SELECT path, title_norm, artist_norm, album_norm, duration, priority_score
                    FROM tracks
                    WHERE is_error = 0 AND {where_clauses}
                    ORDER BY LENGTH(title_norm) ASC, priority_score DESC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
                if like_rows:
                    cands = [
                        (
                            100.0 + _album_bonus(q_tokens, r["album_norm"] or "", r["title_norm"] or ""),
                            int(r["priority_score"] or 0),
                            r["path"],
                            r["title_norm"] or "",
                            r["artist_norm"] or "",
                            int(r["duration"] or 0),
                        )
                        for r in like_rows
                    ]
                    return _dedupe_candidates(cands, limit)

            # 5. Tahap 2: Fuzzy fallback (rapidfuzz C++ SIMD, match_score dari title+artist, album hanya bonus)
            if not q_norm:
                return []

            (
                paths,
                title_norms,
                artist_norms,
                album_norms,
                full_norms,
                durations,
                priorities,
            ) = _load_fuzzy_candidates(conn)
            if not paths:
                return []

            if _rf_process is not None and _rf_fuzz is not None and q_tokens:
                mat_full = _rf_process.cdist(
                    q_tokens,
                    full_norms,
                    scorer=_rf_fuzz.partial_ratio,
                    processor=None,
                )
                mat_title = _rf_process.cdist(
                    q_tokens,
                    title_norms,
                    scorer=_rf_fuzz.partial_ratio,
                    processor=None,
                )
                n_toks = len(q_tokens)
                cands = []
                for idx in range(len(paths)):
                    avg_full = sum(float(mat_full[t][idx]) for t in range(n_toks)) / n_toks
                    if avg_full < 68.0:
                        continue
                    avg_title = sum(float(mat_title[t][idx]) for t in range(n_toks)) / n_toks
                    score = avg_full + avg_title * 0.15 + _album_bonus(
                        q_tokens, album_norms[idx], title_norms[idx]
                    )
                    cands.append(
                        (
                            score,
                            priorities[idx],
                            paths[idx],
                            title_norms[idx],
                            artist_norms[idx],
                            durations[idx],
                        )
                    )
                return _dedupe_candidates(cands, limit)

            # Fallback tanpa rapidfuzz
            cands = []
            for idx, p in enumerate(paths):
                score = _fallback_token_score(q_tokens, full_norms[idx])
                if score >= 68.0:
                    score += _album_bonus(q_tokens, album_norms[idx], title_norms[idx])
                    cands.append(
                        (
                            score,
                            priorities[idx],
                            p,
                            title_norms[idx],
                            artist_norms[idx],
                            durations[idx],
                        )
                    )
            return _dedupe_candidates(cands, limit)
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

            row = conn.execute(
                """
                SELECT path FROM tracks
                WHERE is_error = 0
                  AND (LOWER(path) = ? OR LOWER(path) LIKE ?)
                ORDER BY priority_score DESC
                LIMIT 1
                """,
                (qnorm, f"%/{qnorm}"),
            ).fetchone()
            if row:
                return row["path"]

            if not any(qnorm.endswith(ext) for ext in AUDIO_EXTS):
                for ext in AUDIO_EXTS:
                    cand = qnorm + ext
                    row = conn.execute(
                        """
                        SELECT path FROM tracks
                        WHERE is_error = 0
                          AND (LOWER(path) = ? OR LOWER(path) LIKE ?)
                        ORDER BY priority_score DESC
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
