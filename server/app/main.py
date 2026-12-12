"""Cathode server: library API + resumable file serving + poll triggers."""

import mimetypes
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

from . import comments as commentsmod
from . import db as dbmod
from .config import settings
from .poller import poller
from .subscriptions import Subscription, load_subscriptions, normalize_channel_input, parse_opml, parse_takeout_csv
from .web import ASSETS as WEB_ASSETS, PAGE as WEB_PAGE, STATIC as WEB_STATIC

CHUNK = 1024 * 1024

# Keeps the first time a video was marked watched; re-marking doesn't restart
# the delete-after-watched countdown. Takes the current time as its parameter.
WATCHED_AT_NOW = "watched_at=CASE WHEN watched=1 AND watched_at>0 THEN watched_at ELSE ? END"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Restart-proof user settings: restore whatever was PUT last (saved state
    # wins over env defaults).
    try:
        dbmod.adopt_legacy_db(settings.db_path)
        dbmod.restore_settings_snapshot(settings)
    except Exception:
        pass
    poller.start()
    yield
    poller.stop()


app = FastAPI(title="Cathode", version="0.1.0", lifespan=lifespan)


def _conn() -> sqlite3.Connection:
    return dbmod.connect(settings.db_path)


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "poll_mode": settings.poll_mode,
        "poll_interval_minutes": settings.poll_interval_minutes,
        "last_run": poller.last_run,
        "last_result": poller.last_result,
    }


@app.get("/api/feed")
def feed(limit: int = Query(100, le=5000), unwatched_only: bool = False,
         channel: str | None = None):
    conn = _conn()
    q = ("SELECT id, channel_id, channel_title, title, upload_date, duration, "
         "file_path, thumb_path, filesize, status, published, downloaded_at, watched, "
         "watched_at, CAST(position_seconds AS INTEGER) AS position_seconds, "
         "COALESCE(description, '') AS description "
         # A done row without a file has nothing to play: never list it.
         "FROM videos WHERE status='done' AND file_path IS NOT NULL AND file_path != ''")
    args: list = []
    if unwatched_only:
        q += " AND watched=0"
    if channel:
        q += " AND channel_id=?"
        args.append(channel)
    q += " ORDER BY published DESC LIMIT ?"
    args.append(limit)
    rows = [dict(r) for r in conn.execute(q, args).fetchall()]
    conn.close()
    return {"videos": rows}


class ProgressIn(BaseModel):
    position_seconds: int | float | None = None


@app.post("/api/videos/{video_id}/progress")
def save_progress(video_id: str, body: ProgressIn):
    """Store where playback stopped so it resumes everywhere, from anywhere.

    Also auto-marks watched once you're within the last 5% of the video,
    capped at two minutes so long videos don't finish early. No manual button
    is needed. Progress only ever *sets* watched:
    rewatching a finished video (or opening one by accident) must not quietly
    un-mark it — unwatching is explicit, via POST /watched?watched=false.
    Returns the video's watched state after the update.
    """
    pos = max(0.0, float(body.position_seconds or 0.0))
    conn = _conn()
    row = conn.execute("SELECT duration, watched FROM videos WHERE id=?", (video_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "unknown video")
    duration = row["duration"] or 0
    end_window = min(duration * 0.05, 120.0)
    near_end = duration > 0 and pos >= duration - end_window
    if near_end:
        conn.execute(
            "UPDATE videos SET position_seconds=?, watched=1, " + WATCHED_AT_NOW + " WHERE id=?",
            (pos, dbmod.now(), video_id))
    else:
        conn.execute("UPDATE videos SET position_seconds=? WHERE id=?", (pos, video_id))
    conn.commit()
    conn.close()
    return {"ok": True, "position_seconds": int(pos),
            "watched": near_end or bool(row["watched"])}


class WatchSessionIn(BaseModel):
    id: str
    video_id: str = ""
    day: str
    seconds: float
    channel: str | None = None


class WatchTimeIn(BaseModel):
    sessions: list[WatchSessionIn]


DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


@app.post("/api/watchtime")
def save_watch_time(body: WatchTimeIn):
    """Time spent actually playing, for the Stats tab.

    Each session (one video, one day, one device) arrives with its running
    total, and the larger of stored and sent wins: a batch the phone resends
    after a dropped reply, or replays after being offline, never counts twice.
    Malformed entries are dropped rather than failing the batch, so one bad
    entry can't wedge a phone's queue.
    """
    conn = _conn()
    stored = 0
    for s in body.sessions[:1000]:
        if not s.id or len(s.id) > 64 or not DAY_RE.fullmatch(s.day):
            continue
        secs = max(0.0, min(86400.0, float(s.seconds)))
        row = conn.execute("SELECT channel_title FROM videos WHERE id=?", (s.video_id,)).fetchone()
        channel = (row["channel_title"] if row else None) or s.channel
        conn.execute(
            "INSERT INTO watch_sessions(id, video_id, channel_title, day, seconds, updated) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "seconds=MAX(watch_sessions.seconds, excluded.seconds), "
            "channel_title=COALESCE(watch_sessions.channel_title, excluded.channel_title), "
            "updated=excluded.updated",
            (s.id, s.video_id, channel, s.day, secs, dbmod.now()),
        )
        stored += 1
    conn.commit()
    conn.close()
    return {"ok": True, "stored": stored}


@app.get("/api/stats")
def watch_stats(since: str | None = None):
    """Watch time per day and channel from `since` (the client's local date;
    default 30 days ago), plus the all-time total. Clients do the windowing
    (today, last 7 days) in their own time zone."""
    if since is None:
        since = (date.today() - timedelta(days=29)).isoformat()
    elif not DAY_RE.fullmatch(since):
        raise HTTPException(400, "since must be YYYY-MM-DD")
    conn = _conn()
    rows = [dict(r) for r in conn.execute(
        "SELECT day, COALESCE(channel_title, '') AS channel, SUM(seconds) AS seconds "
        "FROM watch_sessions WHERE day >= ? GROUP BY day, channel ORDER BY day",
        (since,)).fetchall()]
    total = conn.execute(
        "SELECT COALESCE(SUM(seconds), 0) AS total, MIN(day) AS first FROM watch_sessions"
    ).fetchone()
    conn.close()
    return {"since": since, "rows": rows, "total_seconds": total["total"],
            "first_day": total["first"]}


@app.get("/api/videos/{video_id}")
def video_detail(video_id: str):
    conn = _conn()
    row = conn.execute("SELECT * FROM videos WHERE id=?", (video_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "unknown video")
    return dict(row)


class SettingsIn(BaseModel):
    poll_mode: str | None = None  # on_open | periodic | instant
    poll_interval_minutes: int | None = None
    max_resolution: int | None = None
    sponsorblock_remove: str | None = None
    sponsorblock_mark: str | None = None
    keep_days: int | None = None
    backfill_days: int | None = None
    delete_after_watched: bool | None = None
    download_limit_mbps: float | None = None  # 0 = unlimited


SB_KNOWN = {"all", "sponsor", "intro", "outro", "selfpromo", "preview",
            "interaction", "filler", "music_offtopic", "poi_highlight"}


def _clean_sb(value: str) -> str:
    """Keep only real SponsorBlock categories (typos would fail downloads)."""
    seen: list[str] = []
    for tok in (value or "").split(","):
        t = tok.strip().lower()
        if t in SB_KNOWN and t not in seen:
            seen.append(t)
    return ",".join(seen)


@app.get("/api/settings")
def get_settings():
    return {
        "poll_mode": settings.poll_mode,
        "poll_interval_minutes": settings.poll_interval_minutes,
        "max_resolution": settings.max_resolution,
        "sponsorblock_remove": settings.sponsorblock_remove,
        "sponsorblock_mark": settings.sponsorblock_mark,
        "keep_days": settings.keep_days,
        "backfill_days": settings.backfill_days,
        "delete_after_watched": settings.delete_after_watched,
        "watched_grace_hours": settings.watched_grace_hours,
        "download_limit_mbps": settings.download_limit_mbps,
    }


@app.put("/api/settings")
def put_settings(body: SettingsIn):
    if body.poll_mode in ("on_open", "periodic", "instant"):
        settings.poll_mode = body.poll_mode
    if body.poll_interval_minutes is not None:
        settings.poll_interval_minutes = max(1, min(1440, body.poll_interval_minutes))
    if body.max_resolution is not None:
        settings.max_resolution = max(360, min(2160, body.max_resolution))
    if body.sponsorblock_remove is not None:
        settings.sponsorblock_remove = _clean_sb(body.sponsorblock_remove)
    if body.sponsorblock_mark is not None:
        settings.sponsorblock_mark = _clean_sb(body.sponsorblock_mark)
    windows = (settings.keep_days, settings.backfill_days)
    if body.keep_days is not None:
        settings.keep_days = max(0, body.keep_days)
    if body.backfill_days is not None:
        settings.backfill_days = max(0, min(3650, body.backfill_days))
    if (settings.keep_days, settings.backfill_days) != windows:
        # A different window may now include videos yt-dlp skipped as
        # out of range: let the next scan try them again.
        conn = _conn()
        conn.execute("UPDATE videos SET status='pending' WHERE status='skipped'")
        conn.commit()
        conn.close()
    if body.delete_after_watched is not None:
        settings.delete_after_watched = bool(body.delete_after_watched)
    if body.download_limit_mbps is not None:
        settings.download_limit_mbps = max(0.0, min(10000.0, body.download_limit_mbps))
    dbmod.save_settings_snapshot(settings)
    return {"ok": True, "settings": get_settings()}


@app.get("/api/subscriptions")
def subscriptions():
    subs = load_subscriptions(Path(settings.data_dir))
    conn = _conn()
    channels = [dict(r) for r in conn.execute(
        "SELECT id, url, title, last_checked FROM channels ORDER BY title").fetchall()]
    conn.close()
    return {
        "inputs": [{"source_url": s.source_url, "channel_id": s.channel_id,
                    "title": s.title, "origin": s.origin}
                   for s in subs],
        "indexed": channels,
    }


class ChannelIn(BaseModel):
    url: str


@app.post("/api/subscriptions")
def add_subscription(body: ChannelIn):
    """Track one more channel manually — any URL/handle/ID form works."""
    try:
        url = normalize_channel_input(body.url)
    except ValueError as e:
        raise HTTPException(400, str(e))
    data_dir = Path(settings.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    for s in load_subscriptions(data_dir):
        try:
            existing = normalize_channel_input(s.source_url)
        except ValueError:
            existing = (s.source_url or "").strip().rstrip("/")
        if existing == url or (s.channel_id and s.channel_id in url):
            return {"ok": True, "added": False, "reason": "already tracked", "url": url}
    with (data_dir / "channels.txt").open("a", encoding="utf-8") as f:
        f.write(url + "\n")
    scan = poller.scan_async()
    return {"ok": True, "added": True, "url": url,
            "scan_started": bool(scan.get("started")),
            "scan_reason": scan.get("reason", "")}


@app.delete("/api/subscriptions")
def remove_subscription(url: str = Query(...)):
    """Stop tracking a manually-added channel (channels.txt entries only)."""
    data_dir = Path(settings.data_dir)
    path = data_dir / "channels.txt"
    if not path.exists():
        raise HTTPException(404, "nothing to remove")
    try:
        norm = normalize_channel_input(url)
    except ValueError:
        norm = (url or "").strip().rstrip("/")
    lines = path.read_text(encoding="utf-8").splitlines()

    def canon(ln: str) -> str:
        try:
            return normalize_channel_input(ln)
        except ValueError:
            return ln.strip().rstrip("/")

    kept = [ln for ln in lines if canon(ln) != norm]
    if len(kept) == len(lines):
        raise HTTPException(
            404, "not a manually-added channel — re-upload your export to change the rest")
    path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    return {"ok": True, "removed": True}


def _replace_if_valid(dest: Path, text: str, parse) -> int:
    """Swap in an uploaded export only once it parses to at least one channel.

    Validating in place would destroy the previous (working) file whenever a
    bad upload came in. Returns the channel count; 0 leaves dest untouched.
    """
    tmp = dest.with_name(dest.name + ".upload")
    tmp.write_text(text, encoding="utf-8")
    try:
        n = len(parse(tmp))
    except Exception:
        n = 0
    if n == 0:
        tmp.unlink(missing_ok=True)
        return 0
    tmp.replace(dest)
    return n


@app.post("/api/subscriptions/upload")
async def upload_subscriptions(file: UploadFile = File(...)):
    """Upload a subscription export (Takeout/OPML .opml/.xml/.csv, or .txt list)."""
    name = (file.filename or "").lower()
    raw = await file.read()
    if len(raw) > 5_000_000:
        raise HTTPException(400, "file too big (5 MB max)")
    data_dir = Path(settings.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        text = raw.decode("utf-8-sig")
    except Exception:
        raise HTTPException(400, "file must be UTF-8 text")
    if name.endswith((".opml", ".xml")):
        n = _replace_if_valid(data_dir / "subscriptions.opml", text, parse_opml)
        if n == 0:
            raise HTTPException(400, "no channels found — is this a YouTube OPML export?")
        return {"ok": True, "file": "subscriptions.opml", "subscriptions": n}
    if name.endswith(".csv"):
        n = _replace_if_valid(data_dir / "subscriptions.csv", text, parse_takeout_csv)
        if n == 0:
            raise HTTPException(400, "no channels found — is this a Takeout subscriptions.csv?")
        return {"ok": True, "file": "subscriptions.csv", "subscriptions": n}
    if name.endswith(".txt"):
        dest = data_dir / "channels.txt"
        have = set()
        if dest.exists():
            have = {ln.strip() for ln in dest.read_text(encoding="utf-8").splitlines()
                    if ln.strip() and not ln.strip().startswith("#")}
        added = 0
        with dest.open("a", encoding="utf-8") as f:
            for ln in text.splitlines():
                s = ln.strip()
                if s and not s.startswith("#") and s not in have:
                    f.write(s + "\n")
                    have.add(s)
                    added += 1
        return {"ok": True, "file": "channels.txt", "subscriptions": added}
    raise HTTPException(400, "send an .opml, .csv, or .txt file")


@app.post("/api/subscriptions/refresh")
def refresh():
    """Trigger a background scan; returns immediately.

    A full scan (discovery + downloads) takes minutes, far longer than a
    phone's HTTP timeout — so this only *starts* the work. The app then reads
    GET /api/feed (now, and on the next open/sync) for results.
    """
    result = poller.scan_async()
    return {"ok": True, **result}


@app.post("/api/videos/{video_id}/watched")
def mark_watched(video_id: str, watched: bool = True):
    """Mark watched / unwatched by hand. Unwatched also rewinds to the start.

    With delete_after_watched on, the server file is NOT deleted here: the
    poller frees it watched_grace_hours later, so finishing a video by
    accident (a scrub to the end) can still be undone by unmarking it.
    """
    conn = _conn()
    if watched:
        conn.execute("UPDATE videos SET watched=1, " + WATCHED_AT_NOW + " WHERE id=?",
                     (dbmod.now(), video_id))
    else:
        conn.execute("UPDATE videos SET watched=0, watched_at=0, position_seconds=0 WHERE id=?",
                     (video_id,))
    conn.commit()
    conn.close()
    # Kept for older apps that read it; the file is never deleted right away now.
    return {"ok": True, "deleted_server_file": False}


class CommentIn(BaseModel):
    text: str
    parent: str | None = None  # a comment id: post as a reply in its thread


class YouTubeAccountIn(BaseModel):
    cookies: str  # a cookies.txt export, or a "name=value; ..." Cookie header


@app.get("/api/videos/{video_id}/comments")
def video_comments(video_id: str, refresh: bool = False):
    """The video's top YouTube comments (replies carry their thread's id in
    `parent`). Cached for 15 minutes; `refresh` fetches again now."""
    try:
        items, fetched_at = commentsmod.get(video_id, refresh=refresh)
    except commentsmod.CommentError as e:
        raise HTTPException(e.status, str(e))
    return {"comments": items, "fetched_at": fetched_at, "account": commentsmod.account()}


@app.post("/api/videos/{video_id}/comments")
def post_comment(video_id: str, body: CommentIn):
    """Post to YouTube as the signed-in account."""
    try:
        comment = commentsmod.post(video_id, body.text, body.parent or "")
    except commentsmod.CommentError as e:
        raise HTTPException(e.status, str(e))
    return {"ok": True, "comment": comment}


@app.get("/api/youtube/account")
def youtube_account():
    return commentsmod.account()


@app.post("/api/youtube/account")
def youtube_sign_in(body: YouTubeAccountIn):
    """Keep a YouTube session for posting comments. The cookies are checked
    against YouTube first and are never returned by any endpoint."""
    if len(body.cookies) > 200_000:
        raise HTTPException(400, "file too big")
    try:
        return commentsmod.sign_in(body.cookies)
    except commentsmod.CommentError as e:
        raise HTTPException(e.status, str(e))


@app.delete("/api/youtube/account")
def youtube_sign_out():
    return commentsmod.sign_out()


def _resolve_media(rel: str) -> Path:
    # Guard against path traversal: stay inside media_dir. Note pathlib
    # `base / rel` discards base when rel is absolute, so reject those first.
    if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
        raise HTTPException(403, "bad path")
    base = Path(settings.media_dir).resolve()
    p = (base / rel).resolve()
    if p != base and base not in p.parents:
        raise HTTPException(403, "bad path")
    if not p.exists():
        raise HTTPException(404, "file missing (pruned or not downloaded yet)")
    return p


@app.get("/api/videos/{video_id}/stream")
def stream(video_id: str, request: Request):
    conn = _conn()
    row = conn.execute("SELECT file_path FROM videos WHERE id=?", (video_id,)).fetchone()
    conn.close()
    if not row or not row["file_path"]:
        raise HTTPException(404, "not downloaded yet")
    path = _resolve_media(row["file_path"])
    size = path.stat().st_size
    mime, _ = mimetypes.guess_type(str(path))
    mime = mime or "video/mp4"

    # Manual Range handling so dropped connections resume exactly where they
    # stopped (ExoPlayer / DownloadManager both send Range on retry).
    range_h = request.headers.get("range")
    if not range_h:
        return FileResponse(path, media_type=mime, filename=path.name)

    m = re.match(r"bytes=(\d*)-(\d*)", range_h)
    if not m or not (m.group(1) or m.group(2)):
        raise HTTPException(416, "bad range")
    if m.group(1):
        start = int(m.group(1))
        end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
    else:
        # Suffix range ("bytes=-N"): the last N bytes.
        n = int(m.group(2))
        if n == 0:
            raise HTTPException(416, "bad range")
        start, end = max(0, size - n), size - 1
    if start >= size or start > end:
        raise HTTPException(416, "bad range")

    def gen():
        with open(path, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                data = f.read(min(CHUNK, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = {
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
    }
    return StreamingResponse(gen(), status_code=206, headers=headers, media_type=mime)


@app.get("/api/thumbs/{video_id}")
def thumb(video_id: str):
    conn = _conn()
    row = conn.execute("SELECT thumb_path FROM videos WHERE id=?", (video_id,)).fetchone()
    conn.close()
    if not row or not row["thumb_path"]:
        raise HTTPException(404, "no thumbnail")
    path = _resolve_media(row["thumb_path"])
    mime, _ = mimetypes.guess_type(str(path))
    return FileResponse(path, media_type=mime or "image/jpeg")


@app.get("/", response_class=HTMLResponse)
def webapp():
    """Web UI: same library, settings and look as the app."""
    return WEB_PAGE


@app.get("/assets/{name}")
def web_asset(name: str):
    """The web UI's own files (fixed list, so no path tricks)."""
    if name not in WEB_ASSETS:
        raise HTTPException(404, "no such asset")
    return FileResponse(WEB_STATIC / name, media_type=WEB_ASSETS[name],
                        headers={"Cache-Control": "no-cache"})
