"""Grimmory support: no Calibre db needed, book_id key, tolerant locator lookup."""
import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP = tempfile.mkdtemp(prefix="ws-grimmory-test-")
os.environ["DATA_DIR"] = str(Path(_TMP) / "data")
os.environ["MEDIA_ROOT"] = str(Path(_TMP) / "media")
os.environ["CALIBRE_DB"] = str(Path(_TMP) / "does-not-exist.db")
os.environ["ABS_URL"] = "http://abs.test:13378"
os.environ["ABS_TOKEN"] = "secret-token"
Path(os.environ["MEDIA_ROOT"]).mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from src import abs_client, config, mapstore, service  # noqa: E402

LEGIT_ID = "65e88fc2-7d59-49c3-8512-3890e77cc474"


def _frag(value, start, end, book_pct, chapter_pct, source="OEBPS/c1.xhtml"):
    return {"location_source": source, "location_value": value,
            "audio_start": start, "audio_end": end,
            "book_percent": book_pct, "chapter_percent": chapter_pct}


def _write_map(book_id):
    import json
    data = {"book_id": book_id, "audio_duration": 100.0, "fragments": [
        _frag("kobo.1.1", 0.0, 10.0, 0.0, 0.0),
        _frag("kobo.2.1", 10.0, 50.0, 25.0, 50.0, "OEBPS/c2.xhtml"),
        _frag("kobo.2.2", 50.0, 100.0, 75.0, 90.0, "OEBPS/c2.xhtml"),
    ]}
    mapstore.map_path(book_id).write_text(json.dumps(data))


class _Resp:
    status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return {"currentTime": 60.0, "lastUpdate": 5000}


@pytest.fixture
def client(monkeypatch):
    config.save_books({})
    monkeypatch.setattr(abs_client.requests, "get", lambda url, **kw: _Resp())
    return TestClient(service.app)


def test_add_book_with_book_id_key(client):
    r = client.post("/api/books", json={"book_id": 42, "abs_library_item_id": LEGIT_ID})
    assert r.status_code == 200
    assert config.get_book("42")["book_id"] == 42


def test_add_book_requires_an_id(client):
    assert client.post("/api/books", json={}).status_code == 400


def test_mapped_ids_lists_built_maps(client):
    config.save_books({"42": {"book_id": 42}, "43": {"book_id": 43}})
    _write_map("42")
    assert client.get("/api/mapped-ids").json() == {"ids": ["42"]}


def test_position_works_without_calibre_db(client):
    config.save_books({"42": {"book_id": 42, "abs_library_item_id": LEGIT_ID}})
    _write_map("42")
    r = client.get("/position/42")
    assert r.status_code == 200
    body = r.json()
    assert body["locator"]["location_value"] == "kobo.2.2"
    assert body["kobo_current"]["progress_percent"] is None
    assert body["is_forward_move"] is True


def test_position_uses_kobo_percent_from_query(client):
    config.save_books({"42": {"book_id": 42, "abs_library_item_id": LEGIT_ID}})
    _write_map("42")
    assert client.get("/position/42?kobo_progress_percent=80").json()["is_forward_move"] is False
    assert client.get("/position/42?kobo_progress_percent=10").json()["is_forward_move"] is True


@pytest.mark.parametrize("source", ["/OEBPS/c2.xhtml", "OEBPS%2Fc2.xhtml", "Text/c2.xhtml#kobo.2.1"])
def test_locator_lookup_tolerates_source_spelling(source):
    _write_map("42")
    m = mapstore.load_map("42")
    assert m.locator_to_audio(source, "kobo.2.1")["audio_start"] == 10.0


def test_locator_lookup_never_guesses_across_chapters():
    _write_map("42")
    m = mapstore.load_map("42")
    assert m.locator_to_audio("OEBPS/other.xhtml", "kobo.9.9") is None


def test_blank_optional_fields_are_ignored(client):
    """The web form sends "" for fields left empty; that must not fail validation."""
    resp = client.post("/api/books", json={
        "book_id": "77", "title": "", "abs_media_id": "",
        "abs_library_item_id": "li_abc123"})
    assert resp.status_code == 200, resp.text
    book = resp.json()["book"]
    assert "abs_media_id" not in book and "title" not in book


def test_get_item_calls_items_endpoint(monkeypatch):
    from src import abs_client, config
    seen = {}

    class R:
        def raise_for_status(self): pass
        def json(self): return {"media": {"chapters": []}}

    def fake_get(url, headers=None, timeout=None):
        seen["url"] = url
        return R()

    monkeypatch.setattr(config, "ABS_URL", "http://abs:13378")
    monkeypatch.setattr(abs_client.requests, "get", fake_get)
    assert abs_client.get_item("li_abc123") == {"media": {"chapters": []}}
    assert seen["url"] == "http://abs:13378/api/items/li_abc123"


def test_get_item_non_json_reply_explains_itself(monkeypatch):
    import pytest
    from src import abs_client, config

    class R:
        status_code = 200
        url = "http://abs:13378/login"
        headers = {"content-type": "text/html"}
        text = "<html>please log in</html>"
        def raise_for_status(self): pass
        def json(self): raise ValueError("no json")

    monkeypatch.setattr(config, "ABS_URL", "http://abs:13378")
    monkeypatch.setattr(config, "ABS_TOKEN", "SECRET-TOKEN")
    monkeypatch.setattr(abs_client.requests, "get", lambda *a, **k: R())
    with pytest.raises(RuntimeError) as e:
        abs_client.get_item("li_abc123")
    msg = str(e.value)
    assert "text/html" in msg and "/login" in msg and "SECRET-TOKEN" not in msg


def test_chapter_docs_chosen_by_size_when_names_do_not_match():
    from types import SimpleNamespace as D
    from src.chapter_map import build_mapping
    docs = [D(href="OEBPS/cover.xhtml", char_len=40, spine_index=0, fragments=[], text=""),
            D(href="OEBPS/copyright.xhtml", char_len=900, spine_index=1, fragments=[], text="")]
    docs += [D(href=f"OEBPS/part{i:04d}.xhtml", char_len=15000 + 400 * i,
               spine_index=i + 2, fragments=[], text="") for i in range(5)]
    audio = [{"index": i, "start": i * 1000.0, "end": (i + 1) * 1000.0, "dur": 1000.0,
              "title": f"Chapter {i + 1}"} for i in range(5)]
    for i, a in enumerate(audio):
        a["dur"] = (15000 + 400 * i) / 14.5   # steady narration rate
        a["end"] = a["start"] + a["dur"]
    mapping, ev = build_mapping(docs, audio)
    assert ev["doc_selection"] == "size"
    assert ev["mapped_count"] == 5 and ev["verdict"] == "STRONG"
    assert mapping[0]["doc_href"].endswith("part0000.xhtml")


def test_no_chapter_like_docs_is_suspect_not_a_crash():
    from types import SimpleNamespace as D
    from src.chapter_map import build_mapping
    docs = [D(href="a.xhtml", char_len=10, spine_index=0, fragments=[], text="")]
    audio = [{"index": 0, "start": 0.0, "end": 100.0, "dur": 100.0, "title": "x"}]
    _, ev = build_mapping(docs, audio)
    assert ev["verdict"] == "SUSPECT" and ev["mapped_count"] == 0


def test_build_stops_clearly_when_abs_has_no_chapters(tmp_path, monkeypatch):
    import json
    from src import audio_split
    item = tmp_path / "item.json"
    item.write_text(json.dumps({"media": {"chapters": [], "audioFiles": []}}))
    assert audio_split.abs_chapters(str(item)) == []


def _doc(href, idx, title, chars):
    from types import SimpleNamespace as D
    body = (title + " " + "word " * 80) if title else ""
    return D(href=href, char_len=chars, spine_index=idx, fragments=[], text=body)


def test_titles_pair_chapters_despite_filler_sections_between():
    from src.chapter_map import build_mapping
    titles = ["Newboy", "Covenant", "Apprenticeship", "Loyalties", "Chivalry\u2019s Shadow"]
    docs = [_doc("titlepage.html", 0, "", 0), _doc("s001.html", 1, "Copyright", 900)]
    audio, i = [], 0
    audio.append({"index": 0, "start": 0.0, "end": 13.0, "dur": 13.0, "title": "Opening Credits"})
    t = 13.0
    for n, name in enumerate(titles, start=1):
        chars = 30000 + n * 1500
        docs.append(_doc(f"s{10 + n}.html", len(docs), f"{name}", chars))
        if n == 3:   # a short unrelated section between two chapters
            docs.append(_doc("filler.html", len(docs), "Part Two", 1784))
        dur = chars / 14.5
        audio.append({"index": n, "start": t, "end": t + dur, "dur": dur,
                      "title": f"Chapter {n}: {name.replace(chr(0x2019), chr(0x2019))}"})
        t += dur
    audio.append({"index": 6, "start": t, "end": t + 84, "dur": 84.0, "title": "Closing Credits"})
    mapping, ev = build_mapping(docs, audio)
    assert ev["pairing_method"] == "title"
    assert ev["mapped_count"] == 5 and ev["verdict"] == "STRONG"
    assert [m["doc_href"] for m in mapping] == ["s11.html", "s12.html", "s13.html",
                                                "s14.html", "s15.html"]
    assert ev["unmapped_audio_indices"] == [0, 6]


def test_wrong_titles_do_not_force_a_pairing():
    from src.chapter_map import build_mapping
    docs = [_doc(f"s{i}.html", i, f"Unrelated {i}", 20000) for i in range(4)]
    audio = [{"index": i, "start": i * 100.0, "end": i * 100.0 + 100, "dur": 100.0,
              "title": f"Chapter {i}: Something Else {i}"} for i in range(4)]
    _, ev = build_mapping(docs, audio)
    assert ev["pairing_method"] == "position"


def test_short_page_repeating_a_title_is_not_taken_as_the_chapter():
    from src.chapter_map import build_mapping
    docs = [_doc("contents.html", 0, "Newboy", 900),          # contents page
            _doc("ch2.html", 1, "Newboy", 30000),
            _doc("ch3.html", 2, "Covenant", 32000),
            _doc("ch4.html", 3, "Apprenticeship", 31000),
            _doc("ch5.html", 4, "Loyalties", 29000)]
    audio = []
    for i, (name, chars) in enumerate([("Newboy", 30000), ("Covenant", 32000),
                                       ("Apprenticeship", 31000), ("Loyalties", 29000)]):
        d = chars / 14.5
        audio.append({"index": i, "start": i * 3000.0, "end": i * 3000.0 + d, "dur": d,
                      "title": f"Chapter {i + 2}: {name}"})
    mapping, ev = build_mapping(docs, audio)
    assert ev["pairing_method"] == "title"
    assert mapping[0]["doc_href"] == "ch2.html" and ev["verdict"] == "STRONG"


def test_split_keeps_aac_as_m4a(tmp_path, monkeypatch):
    from src import audio_split
    calls = []
    monkeypatch.setattr(audio_split, "_run", lambda cmd: calls.append(cmd))
    res = audio_split.split("/media/a/Book.m4b",
                            [{"index": 1, "start": 12.0, "end": 40.0, "title": "t"}],
                            str(tmp_path))
    assert res[0]["path"].endswith("ch_001.m4a")
    assert "-vn" in calls[0] and "copy" in calls[0]
    res = audio_split.split("/media/a/Book.opus",
                            [{"index": 1, "start": 0.0, "end": 5.0, "title": "t"}],
                            str(tmp_path))
    assert res[0]["path"].endswith("ch_001.mp3") and "libmp3lame" in calls[1]
