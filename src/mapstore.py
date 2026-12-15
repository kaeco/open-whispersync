"""Load an alignment map and do bidirectional position lookups.

audio seconds -> Kobo locator: find the fragment whose [audio_start, audio_end)
    contains t (nearest fragment if in a gap), emit its locator + percents.
Kobo locator -> audio seconds: find the fragment matching (source, value), emit
    its audio_start.
"""
from __future__ import annotations

import bisect
import json
import posixpath
import shutil
from pathlib import Path
from urllib.parse import unquote

from . import config
from .validate import check_book_id


def _chapter_file(source) -> str:
    """Chapter file name only, so path-prefix and encoding differences don't matter."""
    return posixpath.basename(unquote(source or "")).split("#")[0]


class BookMap:
    def __init__(self, data: dict):
        self.data = data
        self.book_id = data.get("book_id", data.get("calibre_book_id"))
        self.frags = data.get("fragments", [])
        self.frags.sort(key=lambda f: f["audio_start"])
        self._starts = [f["audio_start"] for f in self.frags]
        self._by_locator = {
            (f["location_source"], f["location_value"]): f for f in self.frags
        }
        # tolerant index: the same chapter file may be spelled with a leading slash,
        # URL-encoding or a different folder prefix by different Kobo hosts
        self._by_chapter_file = {}
        for f in self.frags:
            self._by_chapter_file.setdefault(
                (_chapter_file(f["location_source"]), f["location_value"]), []).append(f)

    # ---- audio -> kobo ----
    def audio_to_locator(self, t: float) -> dict | None:
        if not self.frags:
            return None
        i = bisect.bisect_right(self._starts, t) - 1
        if i < 0:
            i = 0
        f = self.frags[i]
        # if t is past this fragment's end and there's a next, the reader is really at
        # the boundary; keep the fragment whose start<=t (i) — that's where audio is.
        return {
            "location_source": f["location_source"],
            "location_value": f["location_value"],
            "progress_percent": f["book_percent"],
            "content_source_progress_percent": f["chapter_percent"],
            "audio_start": f["audio_start"],
            "audio_end": f["audio_end"],
        }

    # ---- kobo -> audio ----
    def locator_to_audio(self, source: str, value: str) -> dict | None:
        f = self._by_locator.get((source, value))
        if f is None:
            cands = self._by_chapter_file.get((_chapter_file(source), value), [])
            if len(cands) == 1:
                f = cands[0]
        if f is None:
            # value might be present under a different source path spelling; try value-only
            cands = [x for x in self.frags if x["location_value"] == value]
            if len(cands) == 1:
                f = cands[0]
        if f is None:
            return None
        return {
            "audio_start": f["audio_start"],
            "audio_end": f["audio_end"],
            "progress_percent": f["book_percent"],
            "content_source_progress_percent": f["chapter_percent"],
            "location_source": f["location_source"],
            "location_value": f["location_value"],
        }


def map_path(book_id) -> Path:
    return config.MAPS_DIR / f"{book_id}.json"


def has_map(book_id) -> bool:
    return map_path(book_id).exists()


def delete_map_files(book_id, keep_abs_item: bool = False) -> list:
    """Remove everything a map build leaves behind for one book: the map, the build status,
    log and evidence, the cached ABS item file and the split audio segments.

    This never touches the book's own kepub or audio files, which the registry only points
    at. keep_abs_item=True leaves abs_item_<id>.json alone, for a registry entry that names
    that file itself (the builder never overwrites such a file, so a delete must not either).
    Returns the names removed. Raises ValueError for an id that is not a plain id.
    """
    bid = check_book_id(str(book_id))
    removed = []
    patterns = [(config.MAPS_DIR, f"{bid}.json*"), (config.WORK_DIR, f"build-{bid}.*")]
    if not keep_abs_item:
        patterns.append((config.WORK_DIR, f"abs_item_{bid}.json"))
    for folder, pattern in patterns:
        for p in sorted(folder.glob(pattern)):
            if p.is_file() and not p.is_symlink():
                p.unlink()
                removed.append(p.name)
    segments = config.AUDIO_CHAPTERS_DIR / bid
    if segments.is_dir() and not segments.is_symlink():
        shutil.rmtree(segments)
        removed.append(bid + "/")
    return removed


def load_map(book_id) -> BookMap | None:
    p = map_path(book_id)
    if not p.exists():
        return None
    return BookMap(json.loads(p.read_text()))
