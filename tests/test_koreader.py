"""KOReader support: position paths <-> koboSpan ids, and the two /koreader endpoints."""
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

_TMP = tempfile.mkdtemp(prefix="ws-koreader-test-")
os.environ.setdefault("DATA_DIR", str(Path(_TMP) / "data"))
os.environ.setdefault("MEDIA_ROOT", str(Path(_TMP) / "media"))
os.environ.setdefault("CALIBRE_DB", str(Path(_TMP) / "none.db"))
os.environ.setdefault("ABS_URL", "http://abs.test:13378")
os.environ.setdefault("ABS_TOKEN", "secret-token")
Path(os.environ["MEDIA_ROOT"]).mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from src import abs_client, config, mapstore, service, xpointer  # noqa: E402

LEGIT_ID = "65e88fc2-7d59-49c3-8512-3890e77cc474"
NS = 'xmlns="http://www.w3.org/1999/xhtml"'


def _span(i, text):
    return f'<span class="koboSpan" id="kobo.{i}">{text}</span>'


def _doc(body):
    return f'<?xml version="1.0"?><html {NS}><body><div id="book-columns"><div id="book-inner">{body}</div></div></body></html>'


# chapter 2: p[1..3] have bare spans; p[4] wraps its sentences in one extra <span>,
# the same shape as the real example path .../p[4]/span/span[4]/text().7
CH2 = _doc(
    f'<p>{_span("1.1", "Heading.")}</p>'
    f'<p>{_span("2.1", "First.")}{_span("2.2", "Second.")}</p>'
    f'<p>{_span("3.1", "Third.")}</p>'
    '<p><span>' + "".join(_span(f"4.{k}", f"Sentence {k}.") for k in range(1, 6)) + '</span></p>')
TITLE = _doc(f'<p>{_span("1.1", "Title page.")}</p>')
CH1 = _doc(f'<p>{_span("1.1", "Chapter one text.")}</p>')

OPF = ('<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0"><manifest>'
       '<item id="a" href="titlepage.xhtml" media-type="application/xhtml+xml"/>'
       '<item id="b" href="c1.xhtml" media-type="application/xhtml+xml"/>'
       '<item id="c" href="c2.xhtml" media-type="application/xhtml+xml"/></manifest>'
       '<spine><itemref idref="a"/><itemref idref="b"/><itemref idref="c"/></spine></package>')
CONTAINER = ('<?xml version="1.0"?><container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
             '<rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/>'
             '</rootfiles></container>')


@pytest.fixture
def kepub():
    p = config.MEDIA_ROOT / "t.kepub.epub"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("content.opf", OPF)
        z.writestr("titlepage.xhtml", TITLE)
        z.writestr("c1.xhtml", CH1)
        z.writestr("c2.xhtml", CH2)
    xpointer._CACHE.clear()
    return p


def test_resolve_matches_the_real_example_shape(kepub):
    idx = xpointer.KepubIndex(str(kepub))
    r = idx.resolve("/body/DocFragment[3]/body/div/div/p[4]/span/span[4]/text().7")
    assert r == {"href": "c2.xhtml", "span_id": "kobo.4.4", "offset": 7, "exact": True}


def test_every_marker_round_trips(kepub):
    idx = xpointer.KepubIndex(str(kepub))
    for href, ids in (("c2.xhtml", ["1.1", "2.1", "2.2", "3.1", "4.1", "4.2", "4.5"]),
                      ("c1.xhtml", ["1.1"])):
        for i in ids:
            xp = idx.xpointer_for(href, f"kobo.{i}")
            r = idx.resolve(xp)
            assert r and r["href"] == href and r["span_id"] == f"kobo.{i}" and r["exact"], xp


def test_generated_path_uses_index_only_when_siblings_share_a_name(kepub):
    idx = xpointer.KepubIndex(str(kepub))
    assert idx.xpointer_for("c2.xhtml", "kobo.4.4") == \
        "/body/DocFragment[3]/body/div/div/p[4]/span/span[4]/text().0"
    assert idx.xpointer_for("c1.xhtml", "kobo.1.1") == \
        "/body/DocFragment[2]/body/div/div/p/span/text().0"


def test_partial_and_bad_paths(kepub):
    idx = xpointer.KepubIndex(str(kepub))
    near = idx.resolve("/body/DocFragment[3]/body/div/div/p[4]/span/span[9]/text().0")
    assert near["span_id"] == "kobo.4.1" and near["exact"] is False   # nearest, flagged
    para = idx.resolve("/body/DocFragment[3]/body/div/div/p[2]")
    assert para["span_id"] == "kobo.2.1" and para["exact"] is False
    for bad in ("", "nonsense", "/body/DocFragment[0]/body/p", "/body/DocFragment[99]/body/p",
                "/body/DocFragment[x]/body"):
        assert idx.resolve(bad) is None


# ---- endpoints ----
def _frag(value, start, end, book_pct, source="c2.xhtml"):
    return {"location_source": source, "location_value": value, "audio_start": start,
            "audio_end": end, "book_percent": book_pct, "chapter_percent": book_pct}


@pytest.fixture
def api(kepub, monkeypatch):
    config.save_books({"7": {"book_id": 7, "abs_library_item_id": LEGIT_ID,
                             "kepub_path": str(kepub)}})
    frags = [_frag("kobo.4.1", 0, 10, 10.0), _frag("kobo.4.2", 10, 20, 20.0),
             _frag("kobo.4.3", 20, 30, 30.0), _frag("kobo.4.4", 30, 40, 40.0),
             _frag("kobo.4.5", 40, 50, 50.0)]
    mapstore.map_path("7").write_text(json.dumps({"book_id": 7, "audio_duration": 100.0,
                                                  "fragments": frags}))
    state = {"t": 35.0}
    monkeypatch.setattr(abs_client, "get_progress",
                        lambda item: {"current_time": state["t"], "last_update": 1.0})
    c = TestClient(service.app)
    c.state = state
    return c


def _xp(k):
    return f"/body/DocFragment[3]/body/div/div/p[4]/span/span[{k}]/text().0"


def test_audio_ahead_of_koreader_is_offered(api):
    r = api.get("/koreader/position/7", params={"xpointer": _xp(1), "percentage": 0.12}).json()
    assert r["audio_ahead"] is True
    assert r["xpointer"] == _xp(4)                           # audio is in sentence 4
    assert r["percentage"] == pytest.approx(0.12 + (40.0 - 10.0) / 100)


def test_koreader_ahead_of_audio_is_left_alone(api):
    r = api.get("/koreader/position/7", params={"xpointer": _xp(5), "percentage": 0.5}).json()
    assert r["audio_ahead"] is False


def test_no_saved_koreader_position_offers_the_audio_position(api):
    r = api.get("/koreader/position/7").json()
    assert r["audio_ahead"] is True and r["xpointer"] == _xp(4)
    assert r["percentage"] == pytest.approx(0.40)


def test_unusable_saved_position_is_never_overridden(api):
    r = api.get("/koreader/position/7", params={"xpointer": "garbage", "percentage": 0.9}).json()
    assert r["audio_ahead"] is False and r["device_position_found"] is False


def test_push_from_koreader_is_gated_and_forward_only(api):
    api.state["t"] = 5.0                                      # audio is behind KOReader
    r = api.post("/koreader/push-to-abs/7", json={"xpointer": _xp(4)}).json()
    assert r["action"] == "push_to_abs" and r["target_time"] == 30.0
    assert r["pushed"] is False and "gated" in r              # WHISPERSYNC_ALLOW_ABS_WRITE unset
    api.state["t"] = 45.0                                     # audio already ahead: never move back
    r = api.post("/koreader/push-to-abs/7", json={"xpointer": _xp(2)}).json()
    assert r["action"] == "noop"
    assert api.post("/koreader/push-to-abs/7", json={"xpointer": "x"}).json()["action"] == "noop"
