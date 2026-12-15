"""Map audio chapters (ABS markers) to ebook spine content docs, with an evidence
spot-check BEFORE any alignment runs.

We never assume the off-by-one direction. We enumerate every contiguous offset of the
audio-chapter run against the ebook chapter-doc run and pick the alignment whose
chars-per-second is most consistent (lowest coefficient of variation). Real narration
runs ~14-15 chars/sec very steadily, so the correct alignment stands out sharply
(Empire: CV 0.04 correct vs 0.90 for the wrong offset). Leftover audio chapters at the
head/tail (e.g. an audiobook-only outro) are recorded as unmapped rather than forced
onto a doc.
"""
import re
import statistics as st

CHAPTER_FN = re.compile(r"\d+_Chapter_", re.I)


def is_chapter_doc(href: str) -> bool:
    return bool(CHAPTER_FN.search(href.split("/")[-1]))


# Used only when file names do not follow the "<n>_Chapter_" pattern: a spine doc with at
# least this many characters is treated as a chapter. Front matter (cover, title page,
# copyright, dedication) is far shorter. A wrong guess shifts the pairing, which the
# chars-per-second check below then rejects as SUSPECT instead of aligning badly.
MIN_CHAPTER_CHARS = 1500


def select_chapter_docs(spine_docs):
    """Return (docs, how). Prefer the file-name pattern; otherwise pick by length."""
    named = [d for d in spine_docs if is_chapter_doc(d.href)]
    if len(named) >= 2:
        return named, "filename"
    return [d for d in spine_docs if d.char_len >= MIN_CHAPTER_CHARS], "size"


def _cv(pairs):
    """pairs: list[(audio_dur, char_len)] -> coefficient of variation of chars/sec."""
    rates = [c / d for d, c in pairs if d > 0 and c > 0]
    if len(rates) < 2:
        return float("inf"), 0.0
    m = st.mean(rates)
    return (st.pstdev(rates) / m if m else float("inf")), m


_QUOTES = re.compile("[\u2018\u2019\u201b'`]")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
HEAD_CHARS = 200          # how much of a doc's opening text may hold its chapter title
MIN_TITLE_CHARS = 4
# A title match is only believed if the doc's length fits the chapter's narration time.
# Real narration is about 13-15 characters per second, so this band is generous; it
# rejects contents pages and heading pages that merely repeat a chapter title.
PLAUSIBLE_CPS = (6.0, 30.0)


def _squash(text: str) -> str:
    """Lower-case, drop apostrophes, turn every other symbol into a single space."""
    t = _QUOTES.sub("", text.lower())
    return _NON_ALNUM.sub(" ", t).strip()


def _title_key(title: str) -> str:
    """'Chapter 2: Newboy' -> 'newboy'; a title with no colon is used whole."""
    part = title.split(":", 1)[1] if ":" in title else title
    return _squash(part)


def pair_by_title(spine_docs, audio_chapters):
    """Pair audio chapters with the docs whose opening text holds the chapter title.

    Walks forward only, so pairs stay in reading order. Audio chapters with no matching
    doc (credits, say) and docs with no audio chapter (front matter, extras) are simply
    left unpaired. Returns list[(audio_chapter, doc)]."""
    heads = [(" " + _squash(d.text[:HEAD_CHARS]) + " ") for d in spine_docs]
    pairs, cursor = [], 0
    for ac in audio_chapters:
        key = _title_key(ac["title"])
        if len(key) < MIN_TITLE_CHARS:
            continue
        needle = " " + key + " "
        dur = ac.get("dur") or (ac["end"] - ac["start"])
        if dur <= 0:
            continue
        for j in range(cursor, len(spine_docs)):
            cps = spine_docs[j].char_len / dur
            if PLAUSIBLE_CPS[0] <= cps <= PLAUSIBLE_CPS[1] and needle in heads[j]:
                pairs.append((ac, spine_docs[j]))
                cursor = j + 1
                break
    return pairs


def _pair_by_position(chapter_docs, audio_chapters):
    """Original method: slide the shorter run over the longer, keep the steadiest rate."""
    n_audio, n_docs = len(audio_chapters), len(chapter_docs)
    doc_chars = [d.char_len for d in chapter_docs]
    audio_durs = [c["dur"] for c in audio_chapters]
    best = None  # (cv, a_off, d_off, count)
    if n_audio >= n_docs:
        for off in range(0, n_audio - n_docs + 1):
            cv, _ = _cv(list(zip(audio_durs[off:off + n_docs], doc_chars)))
            if best is None or cv < best[0]:
                best = (cv, off, 0, n_docs)
    else:
        for off in range(0, n_docs - n_audio + 1):
            cv, _ = _cv(list(zip(audio_durs, doc_chars[off:off + n_audio])))
            if best is None or cv < best[0]:
                best = (cv, 0, off, n_audio)
    if best is None:   # no chapter-like docs at all
        return []
    _, a_off, d_off, count = best
    return [(audio_chapters[a_off + k], chapter_docs[d_off + k]) for k in range(count)]


def build_mapping(spine_docs, audio_chapters):
    """spine_docs: ordered list of SpineDoc; audio_chapters: ordered list of dicts with
    'index','start','end','dur','title'. Returns (mapping, evidence).

    Chapter titles are tried first. If they pair at least half of the audio chapters
    they are used, otherwise the position-based method runs. Either way the result goes
    through the same steady-narration-rate check before any alignment starts."""
    chapter_docs, doc_selection = select_chapter_docs(spine_docs)
    n_audio = len(audio_chapters)

    pairs = pair_by_title(spine_docs, audio_chapters)
    if n_audio and len(pairs) >= max(3, (n_audio + 1) // 2):
        method = "title"
    else:
        method = "position"
        pairs = _pair_by_position(chapter_docs, audio_chapters)

    cv, mean_cps = _cv([(ac["dur"], doc.char_len) for ac, doc in pairs])

    mapping, rates = [], []
    for ac, doc in pairs:
        rates.append(doc.char_len / ac["dur"] if ac["dur"] else 0.0)
        mapping.append({
            "audio_index": ac["index"],
            "audio_start": ac["start"],
            "audio_end": ac["end"],
            "audio_dur": ac["dur"],
            "audio_title": ac["title"],
            "doc_href": doc.href,
            "doc_spine_index": doc.spine_index,
            "doc_char_len": doc.char_len,
            "doc_n_fragments": len([f for f in doc.fragments if f.text]),
        })

    sd = st.pstdev(rates) if len(rates) > 1 else 0.0
    outliers = []
    for m in mapping:
        cps = m["doc_char_len"] / m["audio_dur"] if m["audio_dur"] else 0.0
        z = (cps - mean_cps) / sd if sd else 0.0
        m["chars_per_sec"] = round(cps, 2)
        m["cps_z"] = round(z, 2)
        if abs(z) > 2.5:
            outliers.append({"audio_index": m["audio_index"], "doc_href": m["doc_href"],
                             "chars_per_sec": m["chars_per_sec"], "z": m["cps_z"]})

    used_audio = {m["audio_index"] for m in mapping}
    used_docs = {m["doc_href"] for m in mapping}
    evidence = {
        "n_audio_chapters": n_audio,
        "n_ebook_chapter_docs": len(chapter_docs),
        "doc_selection": doc_selection,
        "pairing_method": method,
        "mapped_count": len(mapping),
        "chars_per_sec_mean": round(mean_cps, 2),
        "chars_per_sec_cv": round(cv, 4),
        "verdict": "STRONG" if cv < 0.10 else ("WEAK" if cv < 0.25 else "SUSPECT"),
        "outliers": outliers,
        "unmapped_audio_indices": [a["index"] for a in audio_chapters
                                   if a["index"] not in used_audio],
        "unmapped_doc_hrefs": [d.href for d in chapter_docs if d.href not in used_docs],
    }
    return mapping, evidence
