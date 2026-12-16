"""Deleting a book's map, and removing a book from the list."""
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP = tempfile.mkdtemp(prefix="ws-delete-test-")
os.environ.setdefault("DATA_DIR", str(Path(_TMP) / "data"))
os.environ.setdefault("MEDIA_ROOT", str(Path(_TMP) / "media"))
os.environ.setdefault("CALIBRE_DB", str(Path(_TMP) / "none.db"))
os.environ.setdefault("ABS_URL", "http://abs.test:13378")
os.environ.setdefault("ABS_TOKEN", "secret-token")
Path(os.environ["MEDIA_ROOT"]).mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from src import config, mapstore, service  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Point every data folder at a fresh temporary folder, so no real data is touched."""
    data = tmp_path / "data"
    maps, work, seg = data / "maps", data / "work", data / "audio_chapters"
    for d in (maps, work, seg):
        d.mkdir(parents=True)
    monkeypatch.setattr(config, "MAPS_DIR", maps)
    monkeypatch.setattr(config, "WORK_DIR", work)
    monkeypatch.setattr(config, "AUDIO_CHAPTERS_DIR", seg)
    monkeypatch.setattr(config, "BOOKS_REGISTRY", data / "books.json")
    monkeypatch.setattr(service, "_BUILD_PROCS", {})
    media = tmp_path / "media"
    media.mkdir()
    kepub = media / "book.kepub.epub"
    audio = media / "book.m4b"
    kepub.write_bytes(b"kepub")
    audio.write_bytes(b"audio")
    return {"maps": maps, "work": work, "seg": seg, "kepub": kepub, "audio": audio,
            "client": TestClient(service.app)}


def _make_build(env, bid, registry=None):
    """Create the files a finished build leaves behind for one book id."""
    (env["maps"] / f"{bid}.json").write_text(json.dumps({"book_id": bid, "fragments": []}))
    (env["work"] / f"build-{bid}.status.json").write_text("{}")
    (env["work"] / f"build-{bid}.log").write_text("log")
    (env["work"] / f"build-{bid}.evidence.json").write_text("{}")
    (env["work"] / f"abs_item_{bid}.json").write_text("{}")
    (env["seg"] / bid).mkdir()
    (env["seg"] / bid / "ch1.m4a").write_bytes(b"x")
    entry = {"title": "T" + bid, "kepub_path": str(env["kepub"]), "audio_path": str(env["audio"])}
    entry.update(registry or {})
    config.upsert_book(bid, entry)


def _left(env):
    names = [p.name for p in env["maps"].iterdir()] + [p.name for p in env["work"].iterdir()]
    names += [p.name + "/" for p in env["seg"].iterdir()]
    return sorted(names)


def test_delete_map_removes_build_files_and_keeps_the_book(env):
    _make_build(env, "1")
    r = env["client"].delete("/api/books/1/map")
    assert r.status_code == 200
    assert set(r.json()["removed"]) == {
        "1.json", "build-1.status.json", "build-1.log", "build-1.evidence.json",
        "abs_item_1.json", "1/"}
    assert _left(env) == []
    assert not mapstore.has_map("1")
    assert "1" in config.load_books()                     # still listed, can be rebuilt


def test_remove_book_also_takes_it_off_the_list(env):
    _make_build(env, "1")
    r = env["client"].delete("/api/books/1")
    assert r.status_code == 200
    assert "1" not in config.load_books()
    assert _left(env) == []


def test_the_books_own_files_are_never_touched(env):
    _make_build(env, "1")
    env["client"].delete("/api/books/1")
    assert env["kepub"].read_bytes() == b"kepub"
    assert env["audio"].read_bytes() == b"audio"


def test_other_books_are_left_alone_even_with_a_similar_id(env):
    _make_build(env, "1")
    _make_build(env, "10")
    _make_build(env, "11")
    env["client"].delete("/api/books/1")
    left = _left(env)
    assert "10.json" in left and "11.json" in left
    assert "build-10.log" in left and "10/" in left
    assert "1.json" not in left and "1/" not in left
    assert set(config.load_books()) == {"10", "11"}


def test_a_map_still_building_cannot_be_deleted(env):
    _make_build(env, "1")

    class Running:
        def poll(self):
            return None

    service._BUILD_PROCS["1"] = Running()
    assert env["client"].delete("/api/books/1/map").status_code == 409
    assert env["client"].delete("/api/books/1").status_code == 409
    assert mapstore.has_map("1") and "1" in config.load_books()


def test_a_finished_build_process_does_not_block_delete(env):
    _make_build(env, "1")

    class Done:
        def poll(self):
            return 0

    service._BUILD_PROCS["1"] = Done()
    assert env["client"].delete("/api/books/1/map").status_code == 200


def test_unknown_book_is_a_404(env):
    assert env["client"].delete("/api/books/99/map").status_code == 404
    assert env["client"].delete("/api/books/99").status_code == 404


def test_an_id_that_could_be_a_path_is_refused(env):
    sentinel = env["maps"].parent / "precious.json"
    sentinel.write_text("keep")
    for bad in ("a.b", "x%2Fy", "a%20b", "..%2Fprecious"):
        assert env["client"].delete(f"/api/books/{bad}/map").status_code in (400, 404)
        assert env["client"].delete(f"/api/books/{bad}").status_code in (400, 404)
    assert sentinel.read_text() == "keep"
    with pytest.raises(ValueError):
        mapstore.delete_map_files("../precious")


def test_an_old_entry_with_an_odd_id_can_still_be_taken_off_the_list(env):
    (env["maps"].parent / "precious.json").write_text("keep")
    config.upsert_book("my book", {"title": "odd"})
    r = env["client"].delete("/api/books/my%20book")
    assert r.status_code == 200
    assert r.json()["removed"] == []
    assert "my book" not in config.load_books()
    assert (env["maps"].parent / "precious.json").read_text() == "keep"


def test_an_abs_item_file_the_registry_names_is_kept(env):
    _make_build(env, "1", registry={"abs_item_json": str(env["work"] / "abs_item_1.json")})
    r = env["client"].delete("/api/books/1/map")
    assert r.status_code == 200
    assert "abs_item_1.json" not in r.json()["removed"]
    assert (env["work"] / "abs_item_1.json").exists()


def test_deleting_twice_is_safe(env):
    _make_build(env, "1")
    assert env["client"].delete("/api/books/1/map").status_code == 200
    again = env["client"].delete("/api/books/1/map")
    assert again.status_code == 200 and again.json()["removed"] == []
    assert env["client"].delete("/api/books/1").status_code == 200
    assert env["client"].delete("/api/books/1").status_code == 404
