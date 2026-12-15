"""KOReader positions <-> kepub koboSpan ids.

KOReader saves a reading position as a path into the book, for example

    /body/DocFragment[25]/body/div/div/p[4]/span/span[4]/text().7

DocFragment[n] is the n-th item in the book's reading order (1-based). The rest walks
element by element: a step is the element name, plus [k] (1-based) only when several
siblings share that name. text().7 is a character offset inside the final text.

Because the file Grimmory serves is the same kepub this service builds its map from, that
path lands on a koboSpan, and the span's id is what the alignment map is keyed by. This
module goes both ways: path -> span id, and span id -> path.
"""
from __future__ import annotations

import os
import re
import zipfile
from typing import Optional

from lxml import etree

from .kepub_enum import _opf_path, _spine_hrefs

_XP = re.compile(
    r"^/body/DocFragment\[(?P<frag>\d+)\]"
    r"(?P<path>(?:/[A-Za-z0-9_-]+(?:\[\d+\])?)*)"
    r"(?:/text\(\)(?:\[\d+\])?)?(?:\.(?P<off>\d+))?$")
_STEP = re.compile(r"^(?P<name>[A-Za-z0-9_-]+)(?:\[(?P<idx>\d+)\])?$")


def _local(el) -> Optional[str]:
    return etree.QName(el).localname if isinstance(el.tag, str) else None


def _is_span(el) -> bool:
    return (_local(el) == "span" and "koboSpan" in (el.get("class") or "")
            and (el.get("id") or "").startswith("kobo."))


class KepubIndex:
    """Reading order and parsed documents of one kepub file."""

    def __init__(self, path: str):
        self.path = path
        self._zf = zipfile.ZipFile(path)
        self.spine = [href for _i, href in _spine_hrefs(self._zf, _opf_path(self._zf))]
        self._docs: dict = {}

    def body(self, href: str):
        if href not in self._docs:
            if len(self._docs) >= 8:          # keep memory small on a NAS
                self._docs.pop(next(iter(self._docs)))
            root = etree.fromstring(self._zf.read(href), etree.XMLParser(recover=True))
            self._docs[href] = root if _local(root) == "body" else root.find(".//{*}body")
        return self._docs[href]

    # ---- KOReader path -> koboSpan ----
    def resolve(self, xpointer: str) -> Optional[dict]:
        """Return {'href','span_id','offset','exact'} or None if the path cannot be used.

        exact is False when the path only partly matched (the nearest span is returned)."""
        m = _XP.match((xpointer or "").strip())
        if not m:
            return None
        frag = int(m.group("frag"))
        if not 1 <= frag <= len(self.spine):
            return None
        href = self.spine[frag - 1]
        body = self.body(href)
        if body is None:
            return None
        el, exact, first = body, True, True
        for seg in [s for s in m.group("path").split("/") if s]:
            sm = _STEP.match(seg)
            if first and sm and sm.group("name") == "body":
                first = False                 # the document's own <body>
                continue
            first = False
            idx = int(sm.group("idx") or 1)
            kids = [k for k in el if _local(k) == sm.group("name")]
            if not 0 < idx <= len(kids):
                exact = False
                break
            el = kids[idx - 1]
        span = el if _is_span(el) else None
        if span is None:
            span = next((d for d in el.iter() if isinstance(d.tag, str) and _is_span(d)), None)
            if span is not None:
                exact = False                 # the path stopped above a sentence
        if span is None:
            a = el.getparent()
            while a is not None and not _is_span(a):
                a = a.getparent()
            span, exact = a, False
        if span is None:
            return None
        return {"href": href, "span_id": span.get("id"),
                "offset": int(m.group("off") or 0), "exact": exact}

    # ---- koboSpan -> KOReader path ----
    def xpointer_for(self, href: str, span_id: str, offset: int = 0) -> Optional[str]:
        if href not in self.spine:
            base = href.rsplit("/", 1)[-1]
            match = [h for h in self.spine if h.rsplit("/", 1)[-1] == base]
            if len(match) != 1:
                return None
            href = match[0]
        body = self.body(href)
        if body is None:
            return None
        target = next((e for e in body.iter() if isinstance(e.tag, str) and e.get("id") == span_id), None)
        if target is None:
            return None
        parts, el = [], target
        while el is not None and el is not body:
            same = [k for k in el.getparent() if _local(k) == _local(el)]
            parts.append(_local(el) if len(same) == 1 else f"{_local(el)}[{same.index(el) + 1}]")
            el = el.getparent()
        frag = self.spine.index(href) + 1
        return f"/body/DocFragment[{frag}]/body/" + "/".join(reversed(parts)) + f"/text().{offset}"


_CACHE: dict = {}


def load_index(path: str) -> KepubIndex:
    """One shared index per kepub file; reloaded if the file changes."""
    key = (path, os.path.getmtime(path))
    if key not in _CACHE:
        _CACHE.clear()
        _CACHE[key] = KepubIndex(path)
    return _CACHE[key]
