from __future__ import annotations
import os
import time
from pathlib import Path
from . import config, db
from .metadata import get_audio_metadata

AUDIO_EXTS = (".mp3", ".wav", ".flac", ".m4a")
BATCH_SIZE = 200


def _scan_disk(root_dir: Path) -> dict[str, tuple[float, int, str]]:
    """Scan music directory using os.scandir(), returning {rel_path: (mtime, size, full_path)}."""
    found: dict[str, tuple[float, int, str]] = {}
    root_str = str(root_dir)
    if not os.path.isdir(root_str):
        return found

    stack = [root_str]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            if not entry.name.lower().endswith(AUDIO_EXTS):
                                continue
                            st = entry.stat(follow_symlinks=False)
                            rel = os.path.relpath(entry.path, root_str).replace(
                                os.sep, "/"
                            )
                            found[rel] = (st.st_mtime, st.st_size, entry.path)
                    except OSError:
                        continue
        except OSError:
            continue

    return found


def run_indexer() -> dict[str, int]:
    t0 = time.perf_counter()
    config.setup_inter()
    db.init_db()

    root_dir = config.music_root_dir()
    disk_files = _scan_disk(root_dir)

    conn = db.get_connection()
    added = 0
    updated = 0
    errors = 0
    deleted = 0

    try:
        existing: dict[str, tuple[float, int]] = {
            row["path"]: (row["mtime"], row["size"])
            for row in conn.execute("SELECT path, mtime, size FROM tracks")
        }

        # Hapus file yang sudah tidak ada di disk
        to_delete = [p for p in existing if p not in disk_files]
        if to_delete:
            for i in range(0, len(to_delete), BATCH_SIZE):
                chunk = [(p,) for p in to_delete[i : i + BATCH_SIZE]]
                conn.executemany("DELETE FROM tracks WHERE path = ?", chunk)
                conn.commit()
            deleted = len(to_delete)

        # Proses file baru atau berubah (mtime/size berbeda)
        pending_rows = []
        for rel_path, (mtime, size, full_path) in disk_files.items():
            prev = existing.get(rel_path)
            if prev is not None and prev[0] == mtime and prev[1] == size:
                continue

            is_new = prev is None
            try:
                meta = get_audio_metadata(full_path)
                if meta:
                    title = meta.get("title") or Path(rel_path).stem
                    artist = meta.get("artist") or "Unknown"
                    album = meta.get("album") or "Unknown"
                    t_norm, a_norm, al_norm, f_norm, compact = db.make_search_fields(
                        rel_path, title, artist, album
                    )
                    base_prio = db.compute_base_priority(
                        rel_path,
                        bitrate=int(meta.get("bitrate") or 0),
                        has_cover=bool(meta.get("has_cover")),
                    )
                    pending_rows.append(
                        (
                            rel_path,
                            mtime,
                            size,
                            title,
                            artist,
                            album,
                            int(meta.get("duration") or 0),
                            0,
                            t_norm,
                            a_norm,
                            al_norm,
                            f_norm,
                            compact,
                            base_prio,
                            base_prio,
                        )
                    )
                else:
                    stem = Path(rel_path).stem
                    t_norm, a_norm, al_norm, f_norm, compact = db.make_search_fields(
                        rel_path, stem, "", ""
                    )
                    pending_rows.append(
                        (
                            rel_path,
                            mtime,
                            size,
                            stem,
                            "",
                            "",
                            0,
                            1,
                            t_norm,
                            a_norm,
                            al_norm,
                            f_norm,
                            compact,
                            0,
                            0,
                        )
                    )
                    errors += 1
            except Exception as e:
                print(f"[INDEXER ERROR] {rel_path} -> {e}")
                stem = Path(rel_path).stem
                t_norm, a_norm, al_norm, f_norm, compact = db.make_search_fields(
                    rel_path, stem, "", ""
                )
                pending_rows.append(
                    (
                        rel_path,
                        mtime,
                        size,
                        stem,
                        "",
                        "",
                        0,
                        1,
                        t_norm,
                        a_norm,
                        al_norm,
                        f_norm,
                        compact,
                        0,
                        0,
                    )
                )
                errors += 1

            if is_new:
                added += 1
            else:
                updated += 1

            if len(pending_rows) >= BATCH_SIZE:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO tracks
                        (path, mtime, size, title, artist, album, duration, is_error,
                         title_norm, artist_norm, album_norm, full_norm, compact,
                         base_priority, priority_score)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    pending_rows,
                )
                conn.commit()
                pending_rows.clear()

        if pending_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO tracks
                    (path, mtime, size, title, artist, album, duration, is_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                pending_rows,
            )
            conn.commit()
            pending_rows.clear()

        changed = added + updated + deleted
        if changed > 0:
            db.recompute_priority_scores(conn)
            conn.execute("INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')")
            conn.commit()

        total = conn.execute("SELECT COUNT(*) FROM tracks WHERE is_error = 0").fetchone()[0]
    finally:
        conn.close()

    elapsed = time.perf_counter() - t0
    print(
        f"[INDEXER] selesai dalam {elapsed:.2f}s | total={total} "
        f"(+{added} baru, ~{updated} update, -{deleted} hapus, !{errors} error)"
    )
    return {
        "total": total,
        "added": added,
        "updated": updated,
        "deleted": deleted,
        "errors": errors,
    }


if __name__ == "__main__":
    run_indexer()
