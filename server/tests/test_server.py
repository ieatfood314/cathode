"""Smoke tests for subscription parsing + API (no network, no personal data)."""

import re
from pathlib import Path

from app.subscriptions import (
    load_subscriptions,
    parse_channels_txt,
    parse_opml,
    parse_takeout_csv,
)


def test_parse_opml(tmp_path: Path):
    p = tmp_path / "subs.opml"
    p.write_text("""<?xml version="1.0"?>
<opml><body>
<outline text="Some Channel" title="Some Channel"
  xmlUrl="https://www.youtube.com/feeds/videos.xml?channel_id=UC1234567890123456789012"/>
</body></opml>""")
    subs = parse_opml(p)
    assert len(subs) == 1
    assert subs[0].channel_id == "UC1234567890123456789012"


def test_parse_channels_txt(tmp_path: Path):
    p = tmp_path / "channels.txt"
    p.write_text("# comment\nhttps://www.youtube.com/@example\nUC1234567890123456789012\n")
    subs = parse_channels_txt(p)
    assert len(subs) == 2


def test_parse_takeout_csv(tmp_path: Path):
    p = tmp_path / "subscriptions.csv"
    p.write_text("Channel Id,Channel Url,Channel Title\n"
                 "UCabc,https://www.youtube.com/channel/UCabc,Example\n")
    subs = parse_takeout_csv(p)
    assert subs and subs[0].channel_id == "UCabc"


def test_load_dedupes(tmp_path: Path):
    (tmp_path / "subscriptions.opml").write_text(
        '<opml><body><outline xmlUrl="https://www.youtube.com/feeds/videos.xml'
        '?channel_id=UC1234567890123456789012"/></body></opml>')
    (tmp_path / "channels.txt").write_text(
        "https://www.youtube.com/channel/UC1234567890123456789012\n")
    subs = load_subscriptions(tmp_path)
    assert len(subs) == 1


def test_format_selector():
    from app.downloader import format_selector
    s = format_selector(1080)
    assert "1080" in s and "bv*" in s


def test_resolve_channel_id_uses_videos_tab(monkeypatch):
    from types import SimpleNamespace
    import app.downloader as dl
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd[-1])
        return SimpleNamespace(
            stdout='{"channel_id":"UC0vBXGSyV14uvJ4hECDOl0Q","channel":"Techquickie"}\n')

    monkeypatch.setattr(dl.subprocess, "run", fake_run)
    assert dl.resolve_channel_id("https://www.youtube.com/@techquickie") == (
        "UC0vBXGSyV14uvJ4hECDOl0Q", "Techquickie")
    assert calls == ["https://www.youtube.com/@techquickie/videos"]


def test_api_health():
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    r = c.get("/api/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def _seed_video(c, file_path: str = "fake.mp4") -> str:
    from app import db as dbmod
    from app.config import settings
    conn = dbmod.connect(settings.db_path)
    conn.execute(
        "INSERT OR REPLACE INTO videos(id,status,file_path,published) "
        "VALUES('vid-test','done',?,1)",
        (file_path,),
    )
    conn.commit()
    conn.close()
    return "vid-test"


def test_stream_rejects_absolute_path():
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    _seed_video(c, "/etc/passwd")
    r = c.get("/api/videos/vid-test/stream")
    assert r.status_code == 403


def test_stream_rejects_inverted_range():
    from pathlib import Path as _P
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app
    media = _P(settings.media_dir)
    media.mkdir(parents=True, exist_ok=True)
    (media / "range.mp4").write_bytes(b"x" * 1000)
    c = TestClient(app)
    _seed_video(c, "range.mp4")
    assert c.get("/api/videos/vid-test/stream",
                 headers={"Range": "bytes=500-100"}).status_code == 416
    r = c.get("/api/videos/vid-test/stream", headers={"Range": "bytes=10-19"})
    assert r.status_code == 206 and len(r.content) == 10


def test_refresh_returns_immediately():
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    r = c.post("/api/subscriptions/refresh")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and "started" in body


def test_add_remove_channel(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import settings
    from app import main
    app = main.app
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(main.poller, "scan_async", lambda: {"started": True})
    c = TestClient(app)
    r = c.post("/api/subscriptions", json={"url": "https://www.youtube.com/@example"})
    assert r.status_code == 200 and r.json()["added"] is True
    assert r.json()["scan_started"] is True
    r = c.post("/api/subscriptions", json={"url": "https://www.youtube.com/@example"})
    assert r.json()["added"] is False
    assert c.post("/api/subscriptions", json={"url": "not a url"}).status_code == 400
    r = c.delete("/api/subscriptions", params={"url": "https://www.youtube.com/@example"})
    assert r.json()["removed"] is True
    assert c.delete("/api/subscriptions", params={"url": "https://www.youtube.com/@example"}).status_code == 404


def test_upload_subscriptions(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    c = TestClient(app)
    opml = ('<opml><body><outline text="C" xmlUrl="https://www.youtube.com/feeds/videos.xml'
            '?channel_id=UC1234567890123456789012"/></body></opml>')
    r = c.post("/api/subscriptions/upload", files={"file": ("subs.opml", opml)})
    assert r.status_code == 200 and r.json()["subscriptions"] == 1
    r = c.post("/api/subscriptions/upload", files={"file": ("x.exe", "junk")})
    assert r.status_code == 400
    r = c.post("/api/subscriptions/upload",
               files={"file": ("list.txt", "https://www.youtube.com/@a\nhttps://www.youtube.com/@a\n")})
    assert r.json()["subscriptions"] == 1  # de-duplicated
    subs = c.get("/api/subscriptions").json()["inputs"]
    assert any(s["origin"] == "manual" for s in subs)


def test_sponsorblock_sanitized(monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app
    monkeypatch.setattr(settings, "sponsorblock_remove", "sponsor")
    c = TestClient(app)
    r = c.put("/api/settings", json={"sponsorblock_remove": "sponsor, nonsense, SELFpromo"})
    assert r.json()["settings"]["sponsorblock_remove"] == "sponsor,selfpromo"


def test_watched_frees_server_file_only_after_grace(monkeypatch):
    """Marking watched never deletes right away: a scrub to the end by
    accident must be undoable. The poller frees it after the grace period."""
    import time as _t
    from pathlib import Path as _P
    from fastapi.testclient import TestClient
    from app import db as dbmod
    from app.config import settings
    from app.main import app
    from app.poller import Poller
    media = _P(settings.media_dir)
    media.mkdir(parents=True, exist_ok=True)
    f = media / "gone [abc123].mp4"
    f.write_bytes(b"data")
    conn = dbmod.connect(settings.db_path)
    conn.execute("INSERT OR REPLACE INTO videos(id,status,file_path,watched,watched_at) "
                 "VALUES('abc123','done','gone [abc123].mp4',0,0)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(settings, "delete_after_watched", True)
    monkeypatch.setattr(settings, "watched_grace_hours", 24)
    c = TestClient(app)

    def row():
        conn = dbmod.connect(settings.db_path)
        r = conn.execute("SELECT status, watched, watched_at FROM videos WHERE id='abc123'").fetchone()
        conn.close()
        return r

    def free():
        conn = dbmod.connect(settings.db_path)
        Poller()._free_watched(conn, media)
        conn.close()

    r = c.post("/api/videos/abc123/watched?watched=true")
    assert r.json()["deleted_server_file"] is False
    first = row()["watched_at"]
    assert first > 0
    free()
    assert f.exists() and row()["status"] == "done"
    assert any(v["id"] == "abc123" for v in c.get("/api/feed").json()["videos"])

    # Re-marking keeps the original time; unmarking cancels the countdown.
    c.post("/api/videos/abc123/watched?watched=true")
    assert row()["watched_at"] == first
    c.post("/api/videos/abc123/watched?watched=false")
    assert row()["watched_at"] == 0

    # Past the grace period it goes.
    c.post("/api/videos/abc123/watched?watched=true")
    conn = dbmod.connect(settings.db_path)
    conn.execute("UPDATE videos SET watched_at=? WHERE id='abc123'", (int(_t.time()) - 25 * 3600,))
    conn.commit()
    conn.close()
    free()
    assert not f.exists()
    assert row()["status"] == "deleted"
    assert all(v["id"] != "abc123" for v in c.get("/api/feed").json()["videos"])


def test_normalize_channel_input():
    from app.subscriptions import normalize_channel_input as n
    fake = lambda vid: "https://www.youtube.com/channel/UCresolved"
    assert n("UC1234567890123456789012") == "https://www.youtube.com/channel/UC1234567890123456789012"
    assert n("@t3dotgg") == "https://www.youtube.com/@t3dotgg"
    assert n("t3dotgg") == "https://www.youtube.com/@t3dotgg"
    assert n("https://www.youtube.com/@t3dotgg/videos") == "https://www.youtube.com/@t3dotgg"
    assert n("https://m.youtube.com/@t3dotgg") == "https://www.youtube.com/@t3dotgg"
    assert n("m.youtube.com/@t3dotgg") == "https://www.youtube.com/@t3dotgg"
    assert n("youtube.com/c/SomeName?si=abc") == "https://www.youtube.com/c/SomeName"
    assert n("https://www.youtube.com/user/OldUser/about") == "https://www.youtube.com/user/OldUser"
    assert n("https://www.youtube.com/channel/UCabc/videos") == "https://www.youtube.com/channel/UCabc"
    assert n("https://youtu.be/dQw4w9WgXcQ", resolve_video=fake) == "https://www.youtube.com/channel/UCresolved"
    assert n("https://www.youtube.com/watch?v=dQw4w9WgXcQ", resolve_video=fake) == \
        "https://www.youtube.com/channel/UCresolved"
    assert n("https://www.youtube.com/shorts/dQw4w9WgXcQ", resolve_video=fake) == \
        "https://www.youtube.com/channel/UCresolved"
    for bad in ["", "not a url", "https://example.com/@x", "https://www.youtube.com/playlist?list=PL1",
                "https://www.youtube.com/results?search_query=x"]:
        try:
            n(bad, resolve_video=fake)
        except ValueError:
            continue
        raise AssertionError(f"should have rejected: {bad}")


def test_add_normalizes_and_rejects(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    c = TestClient(app)
    r = c.post("/api/subscriptions", json={"url": "https://m.youtube.com/@example/videos"})
    assert r.status_code == 200 and r.json()["url"] == "https://www.youtube.com/@example"
    r = c.post("/api/subscriptions", json={"url": "@example"})
    assert r.json()["added"] is False  # same channel, different form
    r = c.post("/api/subscriptions", json={"url": "https://vimeo.com/123"})
    assert r.status_code == 400


def test_backfill_filter(monkeypatch):
    import app.downloader as dl
    from app.poller import Poller
    monkeypatch.setattr(dl, "fetch_rss_recent", lambda cid: {"new1": "20990101"})
    monkeypatch.setattr(dl, "resolve_upload_dates",
                        lambda ids: {"old1": "20000101"} if ids else {})
    p = Poller()
    channel_entry = "UC" + "c" * 22
    # The newest uploads (first 10) are kept whatever their date; past them,
    # only in-window dates survive.
    newest = [{"id": f"latest{i}"} for i in range(10)]
    vids = newest + [{"id": "new1"}, {"id": "old1"}, {"id": "mystery1"}, {"id": channel_entry}]
    kept = p._apply_backfill("UCchan", vids, 30)
    ids = [v["id"] for v in kept]
    assert all(f"latest{i}" in ids for i in range(10))
    assert "new1" in ids
    assert "old1" not in ids and "mystery1" not in ids and channel_entry not in ids


def test_cutoff_ymd_format():
    from app.downloader import cutoff_ymd
    import re
    assert re.fullmatch(r"\d{8}", cutoff_ymd(30))
    assert cutoff_ymd(30) < cutoff_ymd(5) <= cutoff_ymd(0)


def test_download_flags_exist_in_ytdlp():
    """Every --flag we pass must exist in the installed yt-dlp.

    A renamed/removed flag fails EVERY download (see: --continuedl), so this
    guards the exact binary the container ships.
    """
    import shutil
    import subprocess
    from app.downloader import BASE_FLAGS, build_download_cmd
    from pathlib import Path
    exe = shutil.which("yt-dlp")
    if exe is None:
        return  # dev machine without yt-dlp: CI image always has it
    help_text = subprocess.run([exe, "--help"], capture_output=True, text=True,
                               timeout=60).stdout
    assert "--continue" in help_text
    cmd = " ".join(build_download_cmd("https://www.youtube.com/watch?v=x", "/tmp/o", Path("/tmp/a")))
    for flag in ["--continue", "--retries", "--fragment-retries", "--retry-sleep",
                 "--socket-timeout", "--embed-metadata", "--embed-chapters",
                 "--write-info-json", "--write-thumbnail",
                 "--merge-output-format", "--download-archive", "--sponsorblock-mark",
                 "--sponsorblock-remove", "--sponsorblock-api"]:
        assert flag in cmd, flag
        assert re.search(rf"(^|\s){re.escape(flag)}(\s|,)", help_text), flag


def test_no_embedded_thumbnail():
    """Cover art breaks phone playback: it is added as a second video stream
    (mjpeg), which ExoPlayer picks as the video track — audio only, no picture.
    """
    import shutil as _sh
    from app.downloader import BASE_FLAGS, build_download_cmd
    from pathlib import Path
    assert "--embed-thumbnail" not in BASE_FLAGS
    assert "--embed-thumbnail" not in " ".join(
        build_download_cmd("https://www.youtube.com/watch?v=x", "/tmp/o", Path("/tmp/a")))
    # sanity: the guard test still validates flags only when yt-dlp exists
    assert _sh.which("yt-dlp") is None or "--embed-thumbnail" not in BASE_FLAGS


def test_backfill_strict_beyond_grace(monkeypatch):
    """Undatable videos past the newest few must NOT download (storage kill)."""
    import app.downloader as dl
    from app.poller import Poller
    monkeypatch.setattr(dl, "fetch_rss_recent", lambda cid: {"new1": "20990101"})
    monkeypatch.setattr(dl, "resolve_upload_dates",
                        lambda ids: {"old1": "20000101"} if ids else {})
    p = Poller()
    vids = [{"id": f"mystery{i}"} for i in range(20)] + [{"id": "old1"}, {"id": "new1"}]
    kept = [v["id"] for v in p._apply_backfill("UCchan", vids, 30)]
    assert all(f"mystery{i}" in kept for i in range(10))   # within grace window
    assert all(f"mystery{i}" not in kept for i in range(11, 20))  # beyond it
    assert "old1" not in kept and "new1" in kept


def test_progress_roundtrip():
    """Save playback position; auto-mark watched near the end."""
    from fastapi.testclient import TestClient
    from app import db as dbmod
    from app.config import settings
    from app.main import app
    conn = dbmod.connect(settings.db_path)
    conn.execute("INSERT OR REPLACE INTO videos(id,status,file_path,duration,watched) "
                 "VALUES('prog1','done','x.mp4',600,0)")
    conn.execute("INSERT OR REPLACE INTO videos(id,status,file_path,duration,watched) "
                 "VALUES('prog2','done','y.mp4',600,0)")
    conn.execute("INSERT OR REPLACE INTO videos(id,status,file_path,duration,watched) "
                 "VALUES('prog3','done','z.mp4',10800,0)")
    conn.commit()
    conn.close()
    c = TestClient(app)
    r = c.post("/api/videos/prog1/progress", json={"position_seconds": 123})
    assert r.status_code == 200 and r.json()["watched"] is False
    conn = dbmod.connect(settings.db_path)
    pos = conn.execute("SELECT position_seconds FROM videos WHERE id='prog1'").fetchone()["position_seconds"]
    conn.close()
    assert pos == 123
    rows = [v for v in c.get("/api/feed?limit=500").json()["videos"] if v["id"] == "prog1"]
    assert rows and rows[0]["position_seconds"] == 123
    # Short videos still auto-watch in their last 5%.
    r = c.post("/api/videos/prog2/progress", json={"position_seconds": 595})
    assert r.json()["watched"] is True
    conn = dbmod.connect(settings.db_path)
    w = conn.execute("SELECT watched FROM videos WHERE id='prog2'").fetchone()["watched"]
    conn.close()
    assert w == 1
    # On a three-hour podcast, 20 minutes left is not near the end.
    r = c.post("/api/videos/prog3/progress", json={"position_seconds": 9600})
    assert r.json()["watched"] is False
    # The percentage window is capped at two minutes for long videos.
    r = c.post("/api/videos/prog3/progress", json={"position_seconds": 10679})
    assert r.json()["watched"] is False
    r = c.post("/api/videos/prog3/progress", json={"position_seconds": 10680})
    assert r.json()["watched"] is True


def _isolated(tmp_path, monkeypatch):
    """Point every server path at tmp_path; returns (media_dir, db_path)."""
    from app.config import settings
    media = tmp_path / "media"
    media.mkdir(parents=True, exist_ok=True)
    (tmp_path / "data").mkdir(exist_ok=True)
    monkeypatch.setattr(settings, "media_dir", str(media))
    monkeypatch.setattr(settings, "data_dir", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "archive_path", str(tmp_path / "data" / "archive.txt"))
    return media, str(tmp_path / "t.db")


def test_backfill_never_deletes(tmp_path, monkeypatch):
    """Backfill only widens what gets downloaded. It used to double as a
    retention window, deleting every older upload on every scan."""
    from app import db as dbmod
    from app.config import settings
    from app.poller import Poller
    media, db_path = _isolated(tmp_path, monkeypatch)
    chan = media / "Chan"
    chan.mkdir()
    f = chan / "20110101 - Ancient [anc123XYZ_-].mp4"
    f.write_bytes(b"v" * 100)
    conn = dbmod.connect(db_path)
    conn.execute("INSERT INTO videos(id,status,file_path,upload_date) "
                 "VALUES('anc123XYZ_-','done','Chan/20110101 - Ancient [anc123XYZ_-].mp4','20110101')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(settings, "backfill_days", 5)
    Poller().scan_once()
    assert f.exists()


def _scan_one(monkeypatch, media, db_path, vid, download_result):
    import app.poller as pollmod
    from app import db as dbmod
    from app.subscriptions import Subscription
    calls = []
    monkeypatch.setattr(pollmod, "discover_channel_videos",
                        lambda url, limit: [{"id": vid, "title": "t"}])
    monkeypatch.setattr(pollmod, "download_video",
                        lambda v, *a, **k: (calls.append(v), download_result)[1])
    conn = dbmod.connect(db_path)
    pollmod.Poller()._scan_subscription(
        conn, Subscription("u", channel_id="UC" + "x" * 22), media, media / "archive.txt")
    conn.close()
    return calls


def test_handle_resolution_is_cached(tmp_path, monkeypatch):
    import app.poller as pollmod
    from app import db as dbmod
    from app.subscriptions import Subscription
    media, db_path = _isolated(tmp_path, monkeypatch)
    url = "https://www.youtube.com/@techquickie"
    conn = dbmod.connect(db_path)
    dbmod.upsert_channel(conn, "UC0vBXGSyV14uvJ4hECDOl0Q", url, "Techquickie")
    monkeypatch.setattr(pollmod, "resolve_channel_id",
                        lambda _: (_ for _ in ()).throw(AssertionError("resolved again")))
    monkeypatch.setattr(pollmod, "discover_channel_videos", lambda url, limit: [])
    assert pollmod.Poller()._scan_subscription(
        conn, Subscription(url), media, media / "archive.txt") == (0, 0, 0)
    conn.close()


def test_removed_videos_never_come_back_as_ghosts(tmp_path, monkeypatch):
    """yt-dlp exits 0 without a file for archived ids; that must not produce a
    'done' row (it showed in the feed and 404'd on play)."""
    from fastapi.testclient import TestClient
    from app import db as dbmod
    from app.main import app
    media, db_path = _isolated(tmp_path, monkeypatch)
    conn = dbmod.connect(db_path)
    conn.execute("INSERT INTO videos(id,status,file_path) VALUES('pruned00001','pruned','')")
    conn.commit()
    conn.close()
    assert _scan_one(monkeypatch, media, db_path, "pruned00001", (True, "")) == []
    # A fresh id that yt-dlp skips is recorded as skipped, not done.
    _scan_one(monkeypatch, media, db_path, "fresh000001", (True, ""))
    conn = dbmod.connect(db_path)
    status = conn.execute("SELECT status FROM videos WHERE id='fresh000001'").fetchone()["status"]
    conn.close()
    assert status == "skipped"
    ids = [v["id"] for v in TestClient(app).get("/api/feed").json()["videos"]]
    assert "pruned00001" not in ids and "fresh000001" not in ids


def test_feed_hides_done_rows_without_file(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import db as dbmod
    from app.main import app
    _, db_path = _isolated(tmp_path, monkeypatch)
    conn = dbmod.connect(db_path)
    conn.execute("INSERT INTO videos(id,status,file_path) VALUES('nofile00001','done','')")
    conn.execute("INSERT INTO videos(id,status,file_path) VALUES('hasfile0001','done','a.mp4')")
    conn.commit()
    conn.close()
    ids = [v["id"] for v in TestClient(app).get("/api/feed").json()["videos"]]
    assert ids == ["hasfile0001"]


def test_video_ids_starting_with_uc_download(tmp_path, monkeypatch):
    media, db_path = _isolated(tmp_path, monkeypatch)
    assert _scan_one(monkeypatch, media, db_path, "UCq3x7aBcDe", (False, "x")) == ["UCq3x7aBcDe"]


def test_newest_uploads_download_despite_backfill(tmp_path, monkeypatch):
    """Backfill 5 days must not stop a channel's newest uploads from
    downloading just because they're 6+ days old."""
    import app.downloader as dl
    import app.poller as pollmod
    from app import db as dbmod
    from app.config import settings
    from app.subscriptions import Subscription
    media, db_path = _isolated(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "backfill_days", 5)
    monkeypatch.setattr(dl, "fetch_rss_recent", lambda cid: {"weekold0001": "20000101"})
    monkeypatch.setattr(dl, "resolve_upload_dates", lambda ids: {})
    monkeypatch.setattr(pollmod, "discover_channel_videos", lambda url, limit: [{"id": "weekold0001"}])
    calls = []
    monkeypatch.setattr(pollmod, "download_video",
                        lambda v, *a, dateafter=None, **k: (calls.append((v, dateafter)), (False, "x"))[1])
    conn = dbmod.connect(db_path)
    pollmod.Poller()._scan_subscription(
        conn, Subscription("u", channel_id="UC" + "x" * 22), media, media / "archive.txt")
    conn.close()
    assert calls == [("weekold0001", None)]


def test_members_only_not_retried(tmp_path, monkeypatch):
    from app import db as dbmod
    media, db_path = _isolated(tmp_path, monkeypatch)
    err = "ERROR: [youtube] abc: This video is available to this channel's members on level: X"
    _scan_one(monkeypatch, media, db_path, "members0001", (False, err))
    conn = dbmod.connect(db_path)
    assert conn.execute("SELECT status FROM videos WHERE id='members0001'").fetchone()["status"] == "unavailable"
    conn.close()
    assert _scan_one(monkeypatch, media, db_path, "members0001", (False, err)) == []
    # Transient errors still retry.
    _scan_one(monkeypatch, media, db_path, "flaky000001", (False, "HTTP Error 403: Forbidden"))
    assert _scan_one(monkeypatch, media, db_path, "flaky000001", (False, "x")) == ["flaky000001"]


def test_bad_upload_keeps_previous_file(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    _isolated(tmp_path, monkeypatch)
    data = tmp_path / "data"
    good_csv = "Channel Id,Channel Url,Channel Title\nUCabc,https://www.youtube.com/channel/UCabc,Good\n"
    (data / "subscriptions.csv").write_text(good_csv)
    good_opml = ('<opml><body><outline xmlUrl="https://www.youtube.com/feeds/videos.xml'
                 '?channel_id=UC1234567890123456789012"/></body></opml>')
    (data / "subscriptions.opml").write_text(good_opml)
    c = TestClient(app)
    assert c.post("/api/subscriptions/upload",
                  files={"file": ("oops.csv", "not,a,takeout\n1,2,3\n")}).status_code == 400
    assert c.post("/api/subscriptions/upload",
                  files={"file": ("oops.opml", "<not xml")}).status_code == 400
    assert c.post("/api/subscriptions/upload",
                  files={"file": ("empty.opml", "<opml><body/></opml>")}).status_code == 400
    assert (data / "subscriptions.csv").read_text() == good_csv
    assert (data / "subscriptions.opml").read_text() == good_opml
    assert not list(data.glob("*.upload"))


def test_progress_never_unwatches(tmp_path, monkeypatch):
    """Opening a finished video for a few seconds used to un-mark it."""
    from fastapi.testclient import TestClient
    from app import db as dbmod
    from app.main import app
    _, db_path = _isolated(tmp_path, monkeypatch)
    conn = dbmod.connect(db_path)
    conn.execute("INSERT INTO videos(id,status,file_path,duration,watched,position_seconds) "
                 "VALUES('seen0000001','done','x.mp4',600,1,600)")
    conn.commit()
    conn.close()
    c = TestClient(app)
    r = c.post("/api/videos/seen0000001/progress", json={"position_seconds": 3})
    assert r.json()["watched"] is True
    assert c.get("/api/videos/seen0000001").json()["watched"] == 1
    # Explicit unwatch clears it and rewinds.
    c.post("/api/videos/seen0000001/watched?watched=false")
    row = c.get("/api/videos/seen0000001").json()
    assert row["watched"] == 0 and row["position_seconds"] == 0


def test_suffix_range(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import db as dbmod
    from app.main import app
    media, db_path = _isolated(tmp_path, monkeypatch)
    (media / "r.mp4").write_bytes(b"0123456789")
    conn = dbmod.connect(db_path)
    conn.execute("INSERT INTO videos(id,status,file_path) VALUES('range000001','done','r.mp4')")
    conn.commit()
    conn.close()
    c = TestClient(app)
    r = c.get("/api/videos/range000001/stream", headers={"Range": "bytes=-4"})
    assert r.status_code == 206 and r.content == b"6789"
    assert r.headers["content-range"] == "bytes 6-9/10"
    r = c.get("/api/videos/range000001/stream", headers={"Range": "bytes=-50"})
    assert r.content == b"0123456789"
    assert c.get("/api/videos/range000001/stream",
                 headers={"Range": "bytes=-"}).status_code == 416


def test_only_one_scan_at_a_time():
    import threading
    from app.poller import Poller
    p = Poller()
    got = []
    barrier = threading.Barrier(8)

    def grab():
        barrier.wait()
        got.append(p._claim())

    ts = [threading.Thread(target=grab) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert got.count(True) == 1
    assert p.scan_async()["started"] is False  # slot still held
    assert p.scan_once() == {"skipped": "already running"}


def test_instant_mode_is_five_minutes(monkeypatch):
    from app.config import settings
    from app.poller import Poller
    monkeypatch.setattr(settings, "poll_mode", "instant")
    monkeypatch.setattr(settings, "poll_interval_minutes", 30)
    assert Poller()._interval() == 300
    monkeypatch.setattr(settings, "poll_mode", "periodic")
    assert Poller()._interval() == 1800


def test_backfill_reuses_known_dates(monkeypatch):
    import app.downloader as dl
    from app.poller import Poller
    asked = []
    monkeypatch.setattr(dl, "fetch_rss_recent", lambda cid: {})
    monkeypatch.setattr(dl, "resolve_upload_dates", lambda ids: (asked.extend(ids), {})[1])
    newest = [{"id": f"latest{i:05d}"} for i in range(10)]
    vids = newest + [{"id": "known000001"}, {"id": "unknown0001"}]
    Poller()._apply_backfill("UCchan", vids, 30, known={"known000001": "20990101"})
    assert asked == ["unknown0001"]  # newest need no dates; known ones aren't re-asked


def test_changing_backfill_retries_skipped(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import db as dbmod
    from app.config import settings
    from app.main import app
    _, db_path = _isolated(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "backfill_days", 5)
    conn = dbmod.connect(db_path)
    conn.execute("INSERT INTO videos(id,status) VALUES('skip0000001','skipped')")
    conn.commit()
    conn.close()
    TestClient(app).put("/api/settings", json={"backfill_days": 30})
    conn = dbmod.connect(db_path)
    assert conn.execute("SELECT status FROM videos WHERE id='skip0000001'").fetchone()["status"] == "pending"
    conn.close()


def test_strip_cover_streams(tmp_path, monkeypatch):
    """Embedded cover art (second video stream) gets remuxed away.

    Needs ffmpeg; skipped on machines without it (the container ships it).
    """
    import shutil
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        return
    from app import db as dbmod
    from app.config import settings
    from app.poller import Poller
    import subprocess
    media = tmp_path / "media"
    media.mkdir(parents=True)
    src = media / "cover1.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc=size=160x120:rate=2",
         "-f", "lavfi", "-i", "color=c=black:size=160x120:rate=2",
         "-f", "lavfi", "-i", "sine=frequency=440",
         "-map", "0:v", "-map", "1:v", "-map", "2:a",
         "-c:v:0", "libx264", "-c:v:1", "mjpeg", "-c:a", "aac", "-t", "1",
         str(src)], check=True, capture_output=True)
    initial = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v",
         "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(src)],
        check=True, capture_output=True, text=True).stdout.strip()
    assert "h264" in initial and "mjpeg" in initial
    conn = dbmod.connect(str(tmp_path / "t.db"))
    conn.execute("INSERT OR REPLACE INTO videos(id,status,file_path) "
                 "VALUES('cover1','done','cover1.mp4')")
    conn.commit()
    monkeypatch.setattr(settings, "media_dir", str(media))
    fixed = Poller()._strip_cover_streams(conn, media)
    conn.close()
    assert fixed == 1
    codecs = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v",
         "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(src)],
        check=True, capture_output=True, text=True).stdout.strip()
    assert "h264" in codecs and "mjpeg" not in codecs


def test_dateafter_flag_with_backfill(monkeypatch):
    from pathlib import Path
    from app import config
    from app.downloader import backfill_dateafter, build_download_cmd
    monkeypatch.setattr(config.settings, "backfill_days", 5)
    da = backfill_dateafter()
    assert da == "now-5days"
    assert da in build_download_cmd("https://www.youtube.com/watch?v=x", "/tmp/o", Path("/tmp/a"), dateafter=da)
    monkeypatch.setattr(config.settings, "backfill_days", 0)
    assert backfill_dateafter() is None
    cmd = build_download_cmd("https://www.youtube.com/watch?v=x", "/tmp/o", Path("/tmp/a"))
    assert "--dateafter" not in cmd


def test_repair_missing_paths(tmp_path, monkeypatch):
    """Regression: yt-dlp names files '[id].ext' — the matcher must find them.

    (The old *id.* glob never matched, so downloads were marked done with
    empty paths and skipped forever.)
    """
    from app import db as dbmod
    from app.poller import Poller
    media = tmp_path / "media"
    chan = media / "SomeChannel"
    chan.mkdir(parents=True)
    (chan / "20240101 - Title One [abc123XYZ_-].mp4").write_bytes(b"v" * 100)
    (chan / "20240101 - Title One [abc123XYZ_-].jpg").write_bytes(b"t" * 10)
    (chan / "20240101 - Title One [abc123XYZ_-].info.json").write_text(
        '{"title": "Title One", "upload_date": "20240101", "duration": 60, '
        '"timestamp": 1704067200, "description": "hi"}')
    (chan / "unrelated.mp4").write_bytes(b"z")
    conn = dbmod.connect(str(tmp_path / "t.db"))
    conn.execute("INSERT INTO videos(id,status,file_path) VALUES('abc123XYZ_-','done','')")
    conn.commit()
    fixed = Poller()._repair_missing_paths(conn, media)
    assert fixed == 1
    row = conn.execute("SELECT file_path, filesize, title, published, duration FROM videos "
                       "WHERE id='abc123XYZ_-'").fetchone()
    assert row["file_path"].endswith(".mp4") and "[abc123XYZ_-]" in row["file_path"]
    assert row["filesize"] == 100
    assert row["title"] == "Title One" and row["published"] == 1704067200
    conn.close()


def test_settings_survive_restore(monkeypatch, tmp_path):
    """PUT /api/settings must persist and re-apply across restarts."""
    from app import db as dbmod
    from app.config import Settings, settings as singleton
    from app.main import app
    db_path = str(tmp_path / "t.db")
    monkeypatch.setattr(singleton, "db_path", db_path)
    from fastapi.testclient import TestClient
    c = TestClient(app)
    r = c.put("/api/settings", json={"keep_days": 10, "backfill_days": 5, "delete_after_watched": True})
    assert r.json()["settings"]["keep_days"] == 10
    # Simulate a restart: fresh settings instance, restored from kv.
    s2 = Settings(_env_file=None)
    s2.db_path = db_path
    dbmod.restore_settings_snapshot(s2)
    assert s2.keep_days == 10 and s2.backfill_days == 5 and s2.delete_after_watched is True
    # Env/compose defaults are always "explicit"; the app's saved value wins.
    s3 = Settings(_env_file=None, keep_days=3)
    s3.db_path = db_path
    dbmod.restore_settings_snapshot(s3)
    assert s3.keep_days == 10


def test_legacy_db_adopted(tmp_path):
    from app import db as dbmod
    legacy = tmp_path / "ruminate.db"
    conn = dbmod.connect(str(legacy))
    conn.execute("INSERT INTO kv(k, v) VALUES('x', 'y')")
    conn.commit()
    conn.close()
    target = tmp_path / "cathode.db"
    dbmod.adopt_legacy_db(str(target))
    assert target.exists() and not legacy.exists()
    conn = dbmod.connect(str(target))
    assert conn.execute("SELECT v FROM kv WHERE k='x'").fetchone()["v"] == "y"
    # Never clobbers an existing database.
    legacy.write_bytes(b"stale")
    dbmod.adopt_legacy_db(str(target))
    assert legacy.read_bytes() == b"stale"


def test_newest_uploads_respect_retention(tmp_path, monkeypatch):
    """A quiet channel's newest 10 can be years old. With "keep 20 days" they
    must not download (they used to, and sat in the library for 20 days)."""
    import app.downloader as dl
    import app.poller as pollmod
    from app import db as dbmod
    from app.config import settings
    from app.subscriptions import Subscription
    media, db_path = _isolated(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "keep_days", 20)
    monkeypatch.setattr(settings, "backfill_days", 5)
    monkeypatch.setattr(dl, "fetch_rss_recent",
                        lambda cid: {"ancient0001": "20200101", "fresh000001": "20990101"})
    monkeypatch.setattr(dl, "resolve_upload_dates", lambda ids: {})
    monkeypatch.setattr(pollmod, "discover_channel_videos", lambda url, limit: [
        {"id": "fresh000001"}, {"id": "ancient0001"}, {"id": "undated0001"}])
    calls = []
    monkeypatch.setattr(pollmod, "download_video",
                        lambda v, *a, dateafter=None, **k: (calls.append((v, dateafter)), (False, "x"))[1])
    conn = dbmod.connect(db_path)
    pollmod.Poller()._scan_subscription(
        conn, Subscription("u", channel_id="UC" + "x" * 22), media, media / "archive.txt")
    conn.close()
    # Undated ones are left to yt-dlp's own date check.
    assert calls == [("fresh000001", "now-20days"), ("undated0001", "now-20days")]


def test_backlog_window_narrowed_by_retention(monkeypatch):
    from app import config
    from app.downloader import backfill_dateafter, keep_dateafter
    monkeypatch.setattr(config.settings, "backfill_days", 30)
    monkeypatch.setattr(config.settings, "keep_days", 20)
    assert backfill_dateafter() == "now-20days" and keep_dateafter() == "now-20days"
    monkeypatch.setattr(config.settings, "keep_days", 0)
    assert backfill_dateafter() == "now-30days" and keep_dateafter() is None


def test_prune_counts_from_upload_date(tmp_path, monkeypatch):
    """Retention is about how old the video is, not when it was downloaded."""
    import time
    from app import db as dbmod
    from app.config import settings
    from app.poller import Poller
    media, db_path = _isolated(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "keep_days", 20)
    now = int(time.time())
    rows = {"oldupload01": ("20200101", now), "newupload01": ("20990101", now),
            "nodateold01": ("", now - 30 * 86400), "nodatenew01": ("", now)}
    conn = dbmod.connect(db_path)
    for vid, (ud, at) in rows.items():
        (media / f"x [{vid}].mp4").write_bytes(b"v")
        conn.execute("INSERT INTO videos(id,status,file_path,upload_date,downloaded_at) "
                     "VALUES(?,'done',?,?,?)", (vid, f"x [{vid}].mp4", ud, at))
    conn.commit()
    Poller()._prune(conn, media)
    status = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM videos")}
    conn.close()
    assert status == {"oldupload01": "pruned", "newupload01": "done",
                      "nodateold01": "pruned", "nodatenew01": "done"}
    assert not (media / "x [oldupload01].mp4").exists()
    assert (media / "x [newupload01].mp4").exists()


def test_changing_retention_retries_skipped(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import db as dbmod
    from app.config import settings
    from app.main import app
    _, db_path = _isolated(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "keep_days", 20)
    conn = dbmod.connect(db_path)
    conn.execute("INSERT INTO videos(id,status) VALUES('skip0000001','skipped')")
    conn.commit()
    conn.close()
    TestClient(app).put("/api/settings", json={"keep_days": 60})
    conn = dbmod.connect(db_path)
    assert conn.execute("SELECT status FROM videos WHERE id='skip0000001'").fetchone()["status"] == "pending"
    conn.close()


def test_watch_time_roundtrip(tmp_path, monkeypatch):
    """Sessions carry running totals: the larger one wins, so a resent or
    replayed batch never double-counts. Stats group by day and channel."""
    from fastapi.testclient import TestClient
    from app import db as dbmod
    from app.main import app
    _, db_path = _isolated(tmp_path, monkeypatch)
    conn = dbmod.connect(db_path)
    conn.execute("INSERT INTO videos(id,channel_title,status,file_path) "
                 "VALUES('wt000000001','Chan A','done','a.mp4')")
    conn.commit()
    conn.close()
    c = TestClient(app)

    def post(*sessions):
        return c.post("/api/watchtime", json={"sessions": list(sessions)}).json()

    s1 = {"id": "s1", "video_id": "wt000000001", "day": "2026-10-27", "seconds": 600}
    assert post(s1)["stored"] == 1
    # Resent with an older (smaller) total: kept at the larger.
    post({**s1, "seconds": 300})
    # Grown since: updated, not added.
    post({**s1, "seconds": 900})
    # A pruned video keeps the channel the phone sent.
    post({"id": "s2", "video_id": "gone0000001", "day": "2026-10-28",
          "seconds": 120, "channel": "Chan B"})
    # Malformed entries are dropped without failing the rest.
    r = post({"id": "", "day": "2026-10-28", "seconds": 5},
             {"id": "s3", "day": "yesterday", "seconds": 5},
             {"id": "s4", "video_id": "wt000000001", "day": "2026-10-28", "seconds": 60})
    assert r["stored"] == 1

    stats = c.get("/api/stats?since=2026-10-01").json()
    rows = {(r["day"], r["channel"]): r["seconds"] for r in stats["rows"]}
    assert rows == {("2026-10-27", "Chan A"): 900, ("2026-10-28", "Chan B"): 120,
                    ("2026-10-28", "Chan A"): 60}
    assert stats["total_seconds"] == 1080
    assert stats["first_day"] == "2026-10-27"
    # The window only limits rows; the total is all-time.
    later = c.get("/api/stats?since=2026-10-28").json()
    assert {r["day"] for r in later["rows"]} == {"2026-10-28"}
    assert later["total_seconds"] == 1080
    assert c.get("/api/stats?since=last-week").status_code == 400


def test_stats_empty(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    _isolated(tmp_path, monkeypatch)
    stats = TestClient(app).get("/api/stats").json()
    assert stats["rows"] == [] and stats["total_seconds"] == 0 and stats["first_day"] is None


def test_unfinished_streams_wait_for_the_vod(tmp_path, monkeypatch):
    """A just-ended stream ("post_live") downloads as only its last minutes —
    a 3h WAN Show came down as 2:30. yt-dlp must reject live/upcoming/
    post_live, and a rejected stream must be retried, not skipped."""
    import subprocess
    import app.downloader as dl
    from app import db as dbmod
    cmd = dl.build_download_cmd("https://www.youtube.com/watch?v=x", "/tmp/o", Path("/tmp/a"))
    filt = cmd[cmd.index("--match-filter") + 1]
    for status in ("is_live", "is_upcoming", "post_live"):
        assert status in filt
    monkeypatch.setattr(dl.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, stdout="[download] AI Is Bursting does not pass filter (...), skipping ..\n", stderr=""))
    ok, err = dl.download_video("livewan0001", tmp_path, tmp_path / "a.txt")
    assert not ok and err == dl.NOT_READY_ERROR
    media, db_path = _isolated(tmp_path, monkeypatch)
    _scan_one(monkeypatch, media, db_path, "livewan0001", (False, dl.NOT_READY_ERROR))
    conn = dbmod.connect(db_path)
    assert conn.execute("SELECT status FROM videos WHERE id='livewan0001'").fetchone()["status"] == "failed"
    conn.close()
    assert _scan_one(monkeypatch, media, db_path, "livewan0001", (False, "x")) == ["livewan0001"]


def test_web_ui_and_assets(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    _isolated(tmp_path, monkeypatch)
    c = TestClient(app)
    page = c.get("/")
    assert page.status_code == 200 and "/assets/cathode.js" in page.text
    for name, ctype in [("cathode.css", "text/css"), ("cathode.js", "text/javascript"), ("vt323.ttf", "font/ttf")]:
        r = c.get("/assets/" + name)
        assert r.status_code == 200 and r.headers["content-type"].startswith(ctype) and r.content
    # Only the fixed list is served: no other files, no path tricks.
    assert c.get("/assets/index.html").status_code == 404
    assert c.get("/assets/..%2Fmain.py").status_code == 404


def test_download_speed_limit(monkeypatch):
    from app.config import settings
    from app.downloader import build_download_cmd, download_timeout
    url, out, arch = "https://www.youtube.com/watch?v=x", "/tmp/o", Path("/tmp/a")
    monkeypatch.setattr(settings, "download_limit_mbps", 0)
    cmd = build_download_cmd(url, out, arch)
    assert "--limit-rate" not in cmd and "--concurrent-fragments" in cmd
    assert download_timeout() == 3600
    monkeypatch.setattr(settings, "download_limit_mbps", 10)
    cmd = build_download_cmd(url, out, arch)
    # 10 Mbit/s = 1.25 MB/s; one fragment thread so the cap is the real total.
    assert cmd[cmd.index("--limit-rate") + 1] == "1250000"
    assert "--concurrent-fragments" not in cmd
    assert download_timeout() == 6400


def test_download_speed_setting_roundtrip(monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app
    monkeypatch.setattr(settings, "download_limit_mbps", 0)
    c = TestClient(app)
    r = c.put("/api/settings", json={"download_limit_mbps": 10})
    assert r.json()["settings"]["download_limit_mbps"] == 10
    # A client that doesn't know the field (older phone app) leaves it alone.
    c.put("/api/settings", json={"keep_days": settings.keep_days})
    assert c.get("/api/settings").json()["download_limit_mbps"] == 10
    assert c.put("/api/settings", json={"download_limit_mbps": -5}).json()["settings"]["download_limit_mbps"] == 0


def test_duration_is_the_files_own(tmp_path, monkeypatch):
    """SponsorBlock cuts make the file shorter than YouTube's figure; the
    library shows the file's length."""
    from app import db as dbmod
    from app import poller
    media = tmp_path / "media"
    media.mkdir()
    main = media / "20240101 - T [abc123XYZ_-].mp4"
    main.write_bytes(b"v")
    info = media / "20240101 - T [abc123XYZ_-].info.json"
    info.write_text('{"title": "T", "upload_date": "20240101", "duration": 1020}')
    conn = dbmod.connect(str(tmp_path / "t.db"))
    conn.execute("INSERT INTO videos(id,status,file_path,duration) VALUES"
                 "('abc123XYZ_-','done',?,1020)", (main.name,))
    conn.commit()
    dur = lambda: conn.execute("SELECT duration FROM videos").fetchone()["duration"]
    p = poller.Poller()
    # A file that can't be probed keeps YouTube's length.
    monkeypatch.setattr(poller, "file_duration", lambda path: 0)
    p._enrich_from_info(conn, "abc123XYZ_-", info, main)
    assert p._fix_durations(conn, media) == 0 and dur() == 1020
    monkeypatch.setattr(poller, "file_duration", lambda path: 960)
    assert p._fix_durations(conn, media) == 1 and dur() == 960
    conn.execute("UPDATE videos SET duration=0")
    p._enrich_from_info(conn, "abc123XYZ_-", info, main)
    assert dur() == 960
    conn.close()


def _comments_env(tmp_path, monkeypatch):
    from app import comments
    from app.config import settings
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "cathode.db"))
    return comments


RAW_COMMENTS = [
    {"id": "Ugtop", "parent": "root", "text": "first", "like_count": 12, "author": "@a",
     "_time_text": "1 day ago", "is_pinned": True, "author_is_uploader": True},
    {"id": "Ugtop.r1", "parent": "Ugtop", "text": "reply", "author": "@b", "like_count": None},
    {"id": "Ugtwo", "parent": "root", "text": "second", "author": "@c"},
]


def test_comments_are_fetched_once_then_cached(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    comments = _comments_env(tmp_path, monkeypatch)
    calls = []

    def fake_fetch(video_id):
        calls.append(video_id)
        return [comments.slim(c) for c in RAW_COMMENTS]
    monkeypatch.setattr(comments, "fetch", fake_fetch)
    c = TestClient(app)
    r = c.get("/api/videos/abcdefghijk/comments").json()
    assert [x["id"] for x in r["comments"]] == ["Ugtop", "Ugtop.r1", "Ugtwo"]
    top, reply = r["comments"][0], r["comments"][1]
    assert top["parent"] == "" and top["likes"] == 12 and top["pinned"] and top["uploader"]
    assert reply["parent"] == "Ugtop" and reply["likes"] == 0
    assert r["account"] == {"signed_in": False, "name": ""}
    c.get("/api/videos/abcdefghijk/comments")
    assert calls == ["abcdefghijk"]
    c.get("/api/videos/abcdefghijk/comments", params={"refresh": True})
    assert len(calls) == 2
    # Not a YouTube id: never reaches yt-dlp.
    assert c.get("/api/videos/--exec=rm/comments").status_code == 404
    assert len(calls) == 2


def test_comments_fall_back_to_the_cache_when_youtube_fails(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    comments = _comments_env(tmp_path, monkeypatch)
    c = TestClient(app)

    def broken(video_id):
        raise comments.CommentError("YouTube took too long")
    monkeypatch.setattr(comments, "fetch", broken)
    r = c.get("/api/videos/abcdefghijk/comments")
    assert r.status_code == 502 and r.json()["detail"] == "YouTube took too long"
    monkeypatch.setattr(comments, "fetch", lambda v: [comments.slim(RAW_COMMENTS[0])])
    c.get("/api/videos/abcdefghijk/comments")
    monkeypatch.setattr(comments, "fetch", broken)
    r = c.get("/api/videos/abcdefghijk/comments", params={"refresh": True})
    assert r.status_code == 200 and len(r.json()["comments"]) == 1


def test_cookie_parsing_and_post_params():
    from app.comments import parse_cookies, post_params
    netscape = ("# Netscape HTTP Cookie File\n"
                ".youtube.com\tTRUE\t/\tTRUE\t1900000000\tSAPISID\tabc/def\n"
                "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1900000000\t__Secure-3PSID\txyz\n"
                ".example.com\tTRUE\t/\tTRUE\t1900000000\tOTHER\tnope\n")
    assert parse_cookies(netscape) == {"SAPISID": "abc/def", "__Secure-3PSID": "xyz"}
    assert parse_cookies("SAPISID=abc/def; LOGIN_INFO=a=b=") == {"SAPISID": "abc/def", "LOGIN_INFO": "a=b="}
    # The value YouTube's own page sends for this video.
    assert post_params("dQw4w9WgXcQ") == "EgtkUXc0dzlXZ1hjUSoCCABQBw%3D%3D"
    assert post_params("dQw4w9WgXcQ", "Ugtop") != post_params("dQw4w9WgXcQ")


def test_sign_in_post_and_sign_out(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    comments = _comments_env(tmp_path, monkeypatch)
    monkeypatch.setattr(comments, "fetch", lambda v: [comments.slim(x) for x in RAW_COMMENTS])
    sent = []
    logged_in = {"responseContext": {"serviceTrackingParams": [
        {"params": [{"key": "logged_in", "value": "1"}]}]},
        "actions": [{"header": {"channelHandle": {"simpleText": "@me"}}}]}
    replies = {"account/account_menu": logged_in}

    def fake_innertube(endpoint, body, cookies):
        sent.append((endpoint, body, cookies))
        return replies[endpoint]
    monkeypatch.setattr(comments, "_innertube", fake_innertube)
    c = TestClient(app)

    # Nothing saved yet: posting is refused before YouTube is asked.
    assert c.post("/api/videos/abcdefghijk/comments", json={"text": "hi"}).status_code == 401
    assert c.post("/api/youtube/account", json={"cookies": "PREF=1"}).status_code == 400
    assert sent == []
    r = c.post("/api/youtube/account", json={"cookies": "SAPISID=s3cret; __Secure-3PSID=x"})
    assert r.json() == {"signed_in": True, "name": "@me"}
    # The cookies stay on the server: readable by its user only, in no reply.
    saved = tmp_path / "youtube_account.json"
    assert saved.stat().st_mode & 0o077 == 0
    assert "s3cret" not in c.get("/api/youtube/account").text
    assert "s3cret" not in c.get("/api/videos/abcdefghijk/comments").text

    replies["comment/create_comment"] = {"actionResult": {"status": "STATUS_SUCCEEDED"},
                                         "actions": [{"createCommentAction": {"commentId": "Ugnew"}}]}
    r = c.post("/api/videos/abcdefghijk/comments", json={"text": "  hello  "})
    assert r.json()["comment"]["id"] == "Ugnew" and r.json()["comment"]["mine"] is True
    endpoint, body, cookies = sent[-1]
    assert endpoint == "comment/create_comment" and body["commentText"] == "hello"
    assert cookies["SAPISID"] == "s3cret"
    # Shown first right away, and kept through a refetch that doesn't have it yet.
    for params in ({}, {"refresh": True}):
        ids = [x["id"] for x in c.get("/api/videos/abcdefghijk/comments", params=params).json()["comments"]]
        assert ids == ["Ugnew", "Ugtop", "Ugtop.r1", "Ugtwo"]

    # A reply to a reply lands at the end of that thread.
    replies["comment/create_comment_reply"] = {"actionResult": {"status": "STATUS_SUCCEEDED"}}
    r = c.post("/api/videos/abcdefghijk/comments", json={"text": "re", "parent": "Ugtop.r1"})
    assert r.json()["comment"]["parent"] == "Ugtop"
    assert sent[-1][1]["createReplyParams"] == comments.post_params("abcdefghijk", "Ugtop")
    ids = [x["id"] for x in c.get("/api/videos/abcdefghijk/comments").json()["comments"]]
    assert ids[:3] == ["Ugnew", "Ugtop", "Ugtop.r1"] and ids[4] == "Ugtwo"

    # YouTube refuses with HTTP 200 and an error action: that is not a post.
    replies["comment/create_comment"] = {"actions": [{"showErrorAction": {"errorMessage": {
        "messageRenderer": {"text": {"simpleText": "Comment failed to post."}}}}}]}
    r = c.post("/api/videos/abcdefghijk/comments", json={"text": "nope"})
    assert r.status_code == 502 and r.json()["detail"] == "Comment failed to post"
    assert c.post("/api/videos/abcdefghijk/comments", json={"text": "   "}).status_code == 400

    assert c.delete("/api/youtube/account").json()["signed_in"] is False
    assert not saved.exists()


def test_feed_carries_description(tmp_path, monkeypatch):
    """The player shows the uploader's description, offline too, so the feed carries it."""
    from fastapi.testclient import TestClient
    from app import db as dbmod
    from app.main import app
    _, db_path = _isolated(tmp_path, monkeypatch)
    conn = dbmod.connect(db_path)
    conn.execute("INSERT INTO videos(id,status,file_path,description) "
                 "VALUES('desc0000001','done','a.mp4','Links below\nmore')")
    conn.commit()
    conn.close()
    v = TestClient(app).get("/api/feed").json()["videos"][0]
    assert v["description"] == "Links below\nmore"
