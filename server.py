"""
X Archiver Server
Local Flask + SQLite backend for the Firefox extension.

Sections:
  1. Config & paths
  2. Database helpers
  3. Media storage (shared by content hash)
  4. Localization (images, videos, thumbnails for nested objects)
  5. Public-provider helpers (quote URL recovery)
  6. Routes
  7. Embedded UI
"""

import os
import re
import json
import sqlite3
import subprocess
import hashlib
import requests
from datetime import datetime, timezone
from flask import Flask, request, jsonify, send_from_directory, render_template
from flask_cors import CORS

YTDLP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "yt-dlp.exe")
COOKIES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")

def ytdlp_base_args() -> list[str]:
    """Common yt-dlp args. Adds cookies.txt when present (helps sensitive/protected)."""
    args = [YTDLP, "-q", "--no-warnings", "--no-playlist"]
    if os.path.isfile(COOKIES):
        args.extend(["--cookies", COOKIES])
    return args

# ---------- 1. Config & paths ----------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_ROOT = os.path.join(BASE_DIR, "database")
os.makedirs(DATA_ROOT, exist_ok=True)

TEMPLATE_DIR = os.path.join(BASE_DIR, "templates")
app = Flask(__name__, template_folder=TEMPLATE_DIR)
CORS(app)

PAGE_SIZE = 20


def db_path(year: str) -> str:
    return os.path.join(DATA_ROOT, f"x_archive_{year}.db")


def media_dir(year: str) -> str:
    d = os.path.join(DATA_ROOT, f"x_media_{year}")
    os.makedirs(d, exist_ok=True)
    return d



def delete_unreferenced_media(year: str, candidates: set[str], conn: sqlite3.Connection) -> list[str]:
    """Delete files that have no remaining rows in media_refs. Returns deleted names."""
    if not candidates:
        return []
    mdir = media_dir(year)
    deleted = []
    c = conn.cursor()
    for fname in candidates:
        other = c.execute(
            "SELECT 1 FROM media_refs WHERE file_path = ? LIMIT 1",
            (fname,),
        ).fetchone()
        if other:
            continue
        fpath = os.path.join(mdir, fname)
        if os.path.exists(fpath):
            try:
                os.remove(fpath)
                deleted.append(fname)
                if fname.startswith("thumb_") and "." in fname:
                    dur_name = fname.rsplit(".", 1)[0] + ".dur"
                    dur_path = os.path.join(mdir, dur_name)
                    if os.path.exists(dur_path):
                        try:
                            os.remove(dur_path)
                            deleted.append(dur_name)
                        except OSError:
                            pass
            except OSError:
                pass
    return deleted


def available_years() -> list[str]:
    if not os.path.isdir(DATA_ROOT):
        return []
    years = []
    for f in os.listdir(DATA_ROOT):
        m = re.match(r"x_archive_(\d{4})\.db$", f)
        if m:
            years.append(m.group(1))
    return sorted(years, reverse=True)


# ---------- 2. Database helpers ----------

def ensure_db(year: str) -> None:
    os.makedirs(DATA_ROOT, exist_ok=True)
    path = db_path(year)
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA foreign_keys = ON")
    c = conn.cursor()
    c.execute("PRAGMA auto_vacuum = INCREMENTAL")
    c.execute("PRAGMA journal_mode = WAL")

    # Schema versioning
    c.execute("""
        CREATE TABLE IF NOT EXISTS schema_info (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    c.execute("SELECT value FROM schema_info WHERE key = 'schema_version'")
    row = c.fetchone()
    current_version = int(row[0]) if row else 0

    c.execute("""
        CREATE TABLE IF NOT EXISTS posts (
            tweet_id TEXT PRIMARY KEY,
            username TEXT,
            url TEXT,
            timestamp TEXT,
            text TEXT,
            replies INTEGER DEFAULT 0,
            reposts INTEGER DEFAULT 0,
            likes INTEGER DEFAULT 0,
            views INTEGER DEFAULT 0,
            quoted_json TEXT,
            poll_json TEXT,
            ancestors_json TEXT,
            card_json TEXT,
            note_json TEXT,
            unavailable_json TEXT,
            community_note_json TEXT,
            archived_at TEXT,
            display_name TEXT,
            verified INTEGER DEFAULT 0,
            verified_type TEXT,
            affiliate_badges_json TEXT,
            avatar_path TEXT
        )
    """)

    # Safety net: add any columns that may be missing from older databases
    c.execute("PRAGMA table_info(posts)")
    post_cols = {row[1] for row in c.fetchall()}
    for col, decl in (
        ("card_json", "TEXT"),
        ("note_json", "TEXT"),
        ("unavailable_json", "TEXT"),
        ("community_note_json", "TEXT"),
        ("archived_at", "TEXT"),
        ("display_name", "TEXT"),
        ("verified", "INTEGER DEFAULT 0"),
        ("verified_type", "TEXT"),
        ("affiliate_badges_json", "TEXT"),
        ("avatar_path", "TEXT"),
        ("original_text", "TEXT"),
        ("translated_from", "TEXT"),
        ("minimal", "INTEGER DEFAULT 0"),
        ("video_duration", "INTEGER"),
        # incomplete-chain (isolated). Column can be dropped with the feature.
        ("chain_incomplete", "INTEGER DEFAULT 0"),
        ("is_article", "INTEGER DEFAULT 0"),
        ("article_preview_json", "TEXT"),
        ("archival_note", "TEXT"),
        ("replying_to", "TEXT"),
    ):
        if col not in post_cols:
            c.execute(f"ALTER TABLE posts ADD COLUMN {col} {decl}")

    c.execute("PRAGMA foreign_keys = ON")

    # media_refs is the sole media ownership table
    c.execute("""
        CREATE TABLE IF NOT EXISTS media_refs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path TEXT NOT NULL,
            tweet_id TEXT NOT NULL,
            media_type TEXT NOT NULL,
            owner_kind TEXT NOT NULL,
            owner_key TEXT,
            created_at TEXT
        )
    """)
    # Migrate: drop FK if present (existing DBs created with the posts-only FK)
    c.execute("PRAGMA foreign_key_list(media_refs)")
    fks = c.fetchall()
    if fks:
        c.execute("PRAGMA foreign_keys = OFF")
        c.execute("ALTER TABLE media_refs RENAME TO media_refs_old")
        c.execute("""
            CREATE TABLE media_refs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT NOT NULL,
                tweet_id TEXT NOT NULL,
                media_type TEXT NOT NULL,
                owner_kind TEXT NOT NULL,
                owner_key TEXT,
                created_at TEXT
            )
        """)
        c.execute("""
            INSERT INTO media_refs (id, file_path, tweet_id, media_type, owner_kind, owner_key, created_at)
            SELECT id, file_path, tweet_id, media_type, owner_kind, owner_key, created_at FROM media_refs_old
        """)
        c.execute("DROP TABLE media_refs_old")
        c.execute("PRAGMA foreign_keys = ON")

    c.execute("CREATE INDEX IF NOT EXISTS idx_media_refs_file ON media_refs(file_path)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_media_refs_tweet ON media_refs(tweet_id)")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_media_refs_unique ON media_refs(file_path, tweet_id, media_type, owner_kind, COALESCE(owner_key, ''))")

    # Indexes on posts
    c.execute("CREATE INDEX IF NOT EXISTS idx_posts_timestamp ON posts(timestamp)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_posts_archived_at ON posts(archived_at)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_posts_username ON posts(username)")

    # ---------- Articles (separate from posts) ----------
    c.execute("""
        CREATE TABLE IF NOT EXISTS articles (
            tweet_id TEXT PRIMARY KEY,
            username TEXT,
            url TEXT,
            timestamp TEXT,
            title TEXT,
            content_json TEXT,
            cover_path TEXT,
            preview_text TEXT,
            replies INTEGER DEFAULT 0,
            reposts INTEGER DEFAULT 0,
            likes INTEGER DEFAULT 0,
            views INTEGER DEFAULT 0,
            archived_at TEXT,
            display_name TEXT,
            verified INTEGER DEFAULT 0,
            verified_type TEXT,
            avatar_path TEXT,
            minimal INTEGER DEFAULT 0
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_articles_timestamp ON articles(timestamp)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_articles_archived_at ON articles(archived_at)")
    c.execute("PRAGMA table_info(articles)")
    art_cols = {row[1] for row in c.fetchall()}
    if "minimal" not in art_cols:
        c.execute("ALTER TABLE articles ADD COLUMN minimal INTEGER DEFAULT 0")

    if current_version < 2:
        c.execute("INSERT OR REPLACE INTO schema_info (key, value) VALUES ('schema_version', '2')")

    conn.commit()
    conn.close()


def get_db(year: str) -> sqlite3.Connection:
    ensure_db(year)
    conn = sqlite3.connect(db_path(year), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# ---------- 3. Media storage (shared by content hash) ----------


def save_avatar(avatar_bytes: bytes, year: str) -> str | None:
    """Store avatar content-addressed. Returns local /media/... path or None."""
    if not avatar_bytes:
        return None
    key = hashlib.sha1(avatar_bytes).hexdigest()[:16]
    ext = "jpg"
    if avatar_bytes.startswith(b"\x89PNG"):
        ext = "png"
    elif avatar_bytes.startswith(b"RIFF") and len(avatar_bytes) > 12 and avatar_bytes[8:12] == b"WEBP":
        ext = "webp"
    elif avatar_bytes.startswith(b"GIF8"):
        ext = "gif"
    fname = f"avatar_{key}.{ext}"
    fpath = os.path.join(media_dir(year), fname)
    if not os.path.exists(fpath):
        with open(fpath, "wb") as f:
            f.write(avatar_bytes)
    return f"/media/{year}/{fname}"


def localize_quote_avatar(obj: dict, year: str, refs_out: list, owner_kind: str = "quote") -> None:
    """Download avatar, store content-addressed, rewrite URL, collect media_ref.
    Prefer the object's own tweet ID as owner_key; fall back to username.
    """
    if not obj or not isinstance(obj, dict):
        return
    username = obj.get("username")
    if not username:
        return
    url = obj.get("url") or ""
    m = re.search(r"/status/(\d+)", url)
    owner_key = m.group(1) if m else username

    avatar_url = obj.get("avatar_url")
    avatar_bytes = download_file(avatar_url, timeout=10) if avatar_url else None
    if avatar_bytes:
        local = save_avatar(avatar_bytes, year)
        if local:
            obj["avatar_url"] = local
            fname = local.split("/")[-1]
            refs_out.append((fname, "avatar", owner_kind, owner_key))
        else:
            obj["avatar_url"] = ""
    else:
        obj["avatar_url"] = ""



def localize_affiliate_badges(obj: dict, year: str, refs_out: list, owner_kind: str = "main") -> None:
    """Download affiliation badge images, store content-addressed, rewrite URLs, collect media_refs."""
    if not obj or not isinstance(obj, dict):
        return
    badges = obj.get("affiliate_badges") or []
    if not isinstance(badges, list):
        return
    url = obj.get("url") or ""
    m = re.search(r"/status/(\d+)", url)
    owner_key = m.group(1) if m else (obj.get("username") or "")
    new_badges = []
    for b in badges:
        if not isinstance(b, dict):
            continue
        img_url = b.get("image_url") or ""
        if not img_url or not img_url.startswith("http"):
            # already local or empty
            if img_url:
                new_badges.append({"image_url": img_url})
            continue
        img_bytes = download_file(img_url, timeout=10)
        if img_bytes:
            local = save_avatar(img_bytes, year)  # reuse avatar storage (small image)
            if local:
                new_badges.append({"image_url": local})
                fname = local.split("/")[-1]
                refs_out.append((fname, "affiliate", owner_kind, owner_key))
    obj["affiliate_badges"] = new_badges if new_badges else []

def is_image_bytes(data: bytes) -> bool:
    """True if the bytes look like a real image, not an error page."""
    if not data or len(data) < 16:
        return False
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return True
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return True
    return False


def download_file(url: str, timeout: int = 15) -> bytes | None:
    try:
        r = requests.get(url, timeout=timeout, stream=True)
        r.raise_for_status()
        return r.content
    except Exception as e:
        print(f"[media] Download failed for {url}: {e}")
        return None






def media_id(url: str) -> str:
    """Stable identifier for a Twimg media file, ignoring size/format query params.
    Used to treat name=small / name=orig / different path variants of the same cover as one picture.
    """
    if not url or not isinstance(url, str):
        return ""
    base = url.split("?")[0]
    m = re.search(r"/media/([^./?]+)", base)
    return m.group(1) if m else base


def media_key(url: str) -> str:
    """Stable 16-char key. Query size/format variants of the same file share one key."""
    base = (url or "").split("?")[0].strip()
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:16]


def get_shared_image(image_url: str, year: str, size: str = "orig") -> str | None:
    """Return a /media/... path for an image, stored once per normalized source URL.
    size: "orig" or "small" (Twimg name=).
    Preserves the original format (png/jpg/webp) so DOM URLs without an extension still work.
    """
    if not image_url or not isinstance(image_url, str):
        return None

    # Extract format from query or extension before we rewrite the URL
    fmt = "jpg"
    if "format=png" in image_url or image_url.split("?")[0].endswith(".png"):
        fmt = "png"
    elif "format=webp" in image_url or image_url.split("?")[0].endswith(".webp"):
        fmt = "webp"
    elif "format=jpg" in image_url or image_url.split("?")[0].endswith((".jpg", ".jpeg")):
        fmt = "jpg"

    name = "small" if size == "small" else "orig"
    base = image_url.split("?")[0]
    if "pbs.twimg.com" in base or "twimg.com" in base:
        url = f"{base}?format={fmt}&name={name}"
    else:
        url = image_url

    key = media_key(url)
    ext = "png" if fmt == "png" else ("webp" if fmt == "webp" else "jpg")
    fname = f"img_{key}.{ext}"
    fpath = os.path.join(media_dir(year), fname)
    if not os.path.exists(fpath):
        data = download_file(url, timeout=20)
        if data and not is_image_bytes(data):
            data = None
        if not data and url != image_url:
            data = download_file(image_url, timeout=20)
            if data and not is_image_bytes(data):
                data = None
        if data:
            with open(fpath, "wb") as f:
                f.write(data)
    if os.path.exists(fpath):
        return f"/media/{year}/{fname}"
    print(f"[media] Image not saved: {image_url}")
    return None


def get_shared_thumbnail(status_url: str, year: str, client_thumb_url: str | None = None, size: str = "orig", tweet_key: str | None = None) -> tuple[str | None, int | None]:
    """Return (local_path, duration_or_None) for a thumbnail. Prefers client-supplied URL.
    Duration is persisted in a companion .dur file so cache hits still return it.
    """
    # Rewrite Twimg thumb URLs to name=small when minimal
    if size == "small" and client_thumb_url and isinstance(client_thumb_url, str) and client_thumb_url.startswith("http"):
        base = client_thumb_url.split("?")[0]
        if "pbs.twimg.com" in base or "twimg.com" in base:
            fmt = "jpg"
            if "format=png" in client_thumb_url or base.endswith(".png"):
                fmt = "png"
            elif "format=webp" in client_thumb_url or base.endswith(".webp"):
                fmt = "webp"
            client_thumb_url = f"{base}?format={fmt}&name=small"

    source = client_thumb_url if (client_thumb_url and isinstance(client_thumb_url, str) and client_thumb_url.startswith("http")) else status_url
    if not source and not tweet_key:
        return None, None
    key = tweet_key or media_key(source or "")
    mdir = media_dir(year)
    prefix = f"thumb_{key}."
    dur_path = os.path.join(mdir, f"thumb_{key}.dur")

    def _read_dur() -> int | None:
        try:
            if os.path.isfile(dur_path):
                with open(dur_path, "r") as f:
                    s = f.read().strip()
                    if s.isdigit():
                        return int(s)
        except Exception:
            pass
        return None

    for fname in os.listdir(mdir):
        if fname.startswith(prefix) and "." in fname and not fname.endswith(".dur"):
            return f"/media/{year}/{fname}", _read_dur()

    if client_thumb_url and isinstance(client_thumb_url, str) and client_thumb_url.startswith("http"):
        ext = "png" if ("format=png" in client_thumb_url or client_thumb_url.endswith(".png")) else "jpg"
        fname = f"thumb_{key}.{ext}"
        fpath = os.path.join(mdir, fname)
        data = download_file(client_thumb_url, timeout=15)
        if data and is_image_bytes(data):
            with open(fpath, "wb") as f:
                f.write(data)
            return f"/media/{year}/{fname}", _read_dur()

    if not status_url:
        return None, None
    key = media_key(status_url)
    prefix = f"thumb_{key}."
    dur_path = os.path.join(mdir, f"thumb_{key}.dur")
    thumb_template = os.path.join(mdir, f"thumb_{key}.%(ext)s")
    try:
        result = subprocess.run(
            ytdlp_base_args() + [
             "--write-thumbnail", "--skip-download",
             "-o", thumb_template,
             "--print", "%(duration)s",
             status_url],
            timeout=45, capture_output=True, text=True,
        )
        duration = None
        if result.stdout:
            for line in result.stdout.strip().splitlines():
                line = line.strip()
                if line.isdigit():
                    duration = int(line)
                    break
        for fname in os.listdir(mdir):
            if fname.startswith(prefix) and "." in fname and not fname.endswith(".dur"):
                # Persist duration only when a thumbnail was actually produced
                if duration is not None:
                    try:
                        with open(dur_path, "w") as f:
                            f.write(str(duration))
                    except Exception:
                        pass
                return f"/media/{year}/{fname}", duration or _read_dur()
    except Exception as e:
        print(f"[media] Thumbnail failed for {status_url}: {e}")
    return None, None


# ---------- 4. Localization (nested objects) ----------

def attach_video_to_obj(obj: dict, year: str, skip: bool = False) -> str | None:
    """Attach a local video path. Videos are keyed by tweet ID so the same tweet always shares one file.
    Only acts when the post actually has a video (has_video or a direct URL).
    Skips the full download when skip is True.
    """
    if not obj or not isinstance(obj, dict):
        return None
    if skip:
        obj["video_url"] = None
        return None
    if obj.get("video_url"):
        return obj["video_url"]

    url = obj.get("url") or ""
    m = re.search(r"/status/(\d+)", url)
    tweet_key = m.group(1) if m else None
    direct = obj.get("direct_video_url")
    has_v = bool(obj.get("has_video"))

    if not has_v and not (direct and isinstance(direct, str) and direct.startswith("http")):
        return None

    if not tweet_key:
        print(f"[video] No tweet ID for video on {url or '(no url)'}")
        return None

    mdir = media_dir(year)
    fname = f"vid_{tweet_key}.mp4"
    fpath = os.path.join(mdir, fname)
    local = f"/media/{year}/{fname}"

    if os.path.exists(fpath):
        obj["video_url"] = local
        return local

    if direct and isinstance(direct, str) and direct.startswith("http"):
        data = download_file(direct, timeout=30)
        if data:
            with open(fpath, "wb") as f:
                f.write(data)
            obj["video_url"] = local
            return local

    if has_v and url:
        try:
            result = subprocess.run(
                ytdlp_base_args() + ["-o", fpath, url],
                timeout=60, capture_output=True, text=True,
            )
            if result.returncode != 0:
                err = (result.stderr or result.stdout or "").strip()[:300]
                if err:
                    print(f"[video] yt-dlp failed for {url}: {err}")
        except Exception as e:
            print(f"[video] yt-dlp exception for {url}: {e}")
        if os.path.exists(fpath):
            obj["video_url"] = local
            return local

    print(f"[video] Not saved for {url}")
    return None



def strip_cover_duplicates(obj: dict) -> None:
    """Remove image_urls entries that are the same media as a card image or article_preview cover.
    Prevents the dual big+small cover download for article links and quoted articles.
    """
    if not isinstance(obj, dict):
        return
    cover_ids = set()
    card = obj.get("card")
    if isinstance(card, dict) and card.get("image"):
        mid = media_id(card["image"])
        if mid:
            cover_ids.add(mid)
    ap = obj.get("article_preview")
    if isinstance(ap, dict) and ap.get("cover"):
        mid = media_id(ap["cover"])
        if mid:
            cover_ids.add(mid)
    if cover_ids and obj.get("image_urls"):
        obj["image_urls"] = [
            u for u in obj["image_urls"]
            if isinstance(u, str) and media_id(u) not in cover_ids
        ]
    # Also recurse into a nested quote so quoted article links are cleaned too
    if isinstance(obj.get("quoted"), dict):
        strip_cover_duplicates(obj["quoted"])


def localize_object_media(obj: dict, year: str, refs_out: list, owner_kind: str = "quote", size: str = "orig", skip_video: bool = False) -> None:
    """Localize images + videos + thumbnails for a quote/ancestor (and any nested quote).
    Rewrites fields in-place. Records media_refs.
    Each object contributes its own tweet ID as owner_key when available.
    size is "orig" or "small". skip_video skips the full video file.
    """
    if not obj or not isinstance(obj, dict):
        return

    url = obj.get("url") or ""
    key = None
    m = re.search(r"/status/(\d+)", url)
    if m:
        key = m.group(1)

    # Normalize duration
    if obj.get("video_duration") is not None and not isinstance(obj.get("video_duration"), int):
        try:
            obj["video_duration"] = int(obj["video_duration"])
        except Exception:
            obj["video_duration"] = None

    # Images. Drop video posters so they are not saved as broken extra thumbnails.
    urls = obj.get("image_urls") or []
    local_imgs = []
    for u in urls:
        if not u or not isinstance(u, str):
            continue
        if re.search(r"video_thumb|amplify_video_thumb|ext_tw_video_thumb", u):
            continue
        path = get_shared_image(u, year, size=size)
        if path:
            local_imgs.append(path)
            fname = path.split("/")[-1]
            refs_out.append((fname, "image", owner_kind, key))
    if local_imgs:
        obj["image_urls"] = local_imgs

    # Thumbnail only for actual video/GIF media.
    # In full mode we still record it (API hides it when a video file exists);
    # in minimal mode it is the only visual.
    thumb_url = obj.get("video_thumb_url")
    if (obj.get("has_video") and thumb_url and isinstance(thumb_url, str)
            and thumb_url.startswith("http") and not obj.get("video_thumb")):
        thumb_path, _ = get_shared_thumbnail(url or thumb_url, year, client_thumb_url=thumb_url, size=size, tweet_key=key)
        if thumb_path:
            obj["video_thumb"] = thumb_path
            fname = thumb_path.split("/")[-1]
            refs_out.append((fname, "thumb", owner_kind, key))

    # Recurse into nested quote first (it will compute its own key)
    if obj.get("quoted"):
        localize_object_media(obj["quoted"], year, refs_out, owner_kind="nested_quote", size=size, skip_video=skip_video)

    # Video
    local_vid = attach_video_to_obj(obj, year, skip=skip_video)
    if local_vid:
        fname = local_vid.split("/")[-1]
        refs_out.append((fname, "video", owner_kind, key))

    # Thumbnail fallback only for real video/GIF media that still lacks a thumb.
    # Prefer a known poster; otherwise yt-dlp. Runs in both modes (API hides the
    # thumb when a full video file is present).
    if obj.get("has_video") and not obj.get("video_thumb"):
        known_poster = obj.get("video_thumb_url") if isinstance(obj.get("video_thumb_url"), str) else ""
        thumb_path, duration = None, None
        if known_poster.startswith("http"):
            thumb_path, duration = get_shared_thumbnail(
                url or known_poster, year, client_thumb_url=known_poster, size=size, tweet_key=key
            )
        if not thumb_path and url:
            thumb_path, duration = get_shared_thumbnail(url, year, size=size, tweet_key=key)
        if thumb_path:
            obj["video_thumb"] = thumb_path
            fname = thumb_path.split("/")[-1]
            refs_out.append((fname, "thumb", owner_kind, key))
        if duration is not None and obj.get("video_duration") is None:
            obj["video_duration"] = duration


# ---------- 5. Post model & public provider ----------

def localize_avatars(obj: dict, year: str, refs_out: list, owner_kind: str) -> None:
    """Localize this object's avatar and its nested quote's avatar."""
    if not isinstance(obj, dict):
        return
    localize_quote_avatar(obj, year, refs_out, owner_kind=owner_kind)
    if isinstance(obj.get("quoted"), dict):
        nested_kind = "nested_quote" if owner_kind == "quote" else owner_kind + "_quote"
        localize_quote_avatar(obj["quoted"], year, refs_out, owner_kind=nested_kind)


def localize_card_images(obj: dict, year: str, refs_out: list, owner_kind: str) -> None:
    """Localize card images on this object and its nested quote."""
    if not isinstance(obj, dict):
        return
    card = obj.get("card")
    if isinstance(card, dict) and card.get("image"):
        local = get_shared_image(card["image"], year, size="small")
        if local:
            card["image"] = local
            fname = local.split("/")[-1]
            refs_out.append((fname, "image", owner_kind, "card"))
    if isinstance(obj.get("quoted"), dict):
        nested_kind = "nested_quote" if owner_kind == "quote" else owner_kind + "_quote"
        localize_card_images(obj["quoted"], year, refs_out, owner_kind=nested_kind)


def fetch_public_post(tweet_id: str) -> dict | None:
    """Fetch a public post via fxtwitter and return a provider dict the rest of the code understands.
    This is the single public provider. Swap the implementation here if needed.
    """
    if not tweet_id or not str(tweet_id).isdigit():
        return None
    try:
        r = requests.get(
            f"https://api.fxtwitter.com/status/{tweet_id}",
            timeout=15,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        if r.status_code != 200:
            return None
        data = r.json()
        tweet = data.get("tweet") if isinstance(data, dict) else None
        if not isinstance(tweet, dict) or not tweet.get("id"):
            return None

        # Tombstone — keep any message the provider supplied
        if tweet.get("type") == "tombstone":
            msg = (tweet.get("text") or tweet.get("tombstone_text") or "").strip()
            return {
                "__typename": "TweetTombstone",
                "id_str": str(tweet_id),
                "tombstone": msg or None,
            }

        author = tweet.get("author") or {}
        # fxtwitter: replying_to is the handle (string), replying_to_status is the parent id.
        replying = tweet.get("replying_to")
        reply_handle = ""
        if isinstance(replying, str):
            reply_handle = replying.lstrip("@")
        elif isinstance(replying, dict):
            reply_handle = (replying.get("screen_name") or "").lstrip("@")
        parent_id = tweet.get("replying_to_status") or ""
        if not parent_id and isinstance(replying, dict):
            parent_id = replying.get("status") or ""

        # Media in the shape post_from_provider already understands
        media_details = []
        media_obj = tweet.get("media") or {}
        if isinstance(media_obj, dict):
            for p in media_obj.get("photos") or []:
                if isinstance(p, dict) and p.get("url"):
                    media_details.append({"type": "photo", "media_url_https": p["url"]})
            for v in media_obj.get("videos") or []:
                if not isinstance(v, dict):
                    continue
                media_details.append({
                    "type": "video",
                    "media_url_https": v.get("thumbnail_url") or v.get("url"),
                    "video_info": {
                        "variants": [{"url": v.get("url"), "content_type": "video/mp4"}]
                    } if v.get("url") else {},
                })

        quoted = None
        q = tweet.get("quote")
        if isinstance(q, dict) and q.get("id"):
            qauthor = q.get("author") or {}
            quoted = {
                "id_str": str(q.get("id")),
                "id": str(q.get("id")),
                "text": q.get("text") or "",
                "user": {
                    "screen_name": qauthor.get("screen_name") or "",
                    "name": qauthor.get("name") or "",
                },
            }
            qmedia = q.get("media") or {}
            if isinstance(qmedia, dict) and (qmedia.get("videos") or qmedia.get("photos")):
                quoted["mediaDetails"] = []
                for v in qmedia.get("videos") or []:
                    if isinstance(v, dict):
                        quoted["mediaDetails"].append({
                            "type": "video",
                            "media_url_https": v.get("thumbnail_url") or v.get("url"),
                            "video_info": {"variants": [{"url": v.get("url"), "content_type": "video/mp4"}]} if v.get("url") else {},
                        })
            # One more level: quote of a quote that holds the video
            nq = q.get("quote")
            if isinstance(nq, dict) and nq.get("id"):
                quoted["quoted"] = {
                    "id_str": str(nq.get("id")),
                    "url": nq.get("url") or "",
                    "text": nq.get("text") or "",
                }
                nmedia = nq.get("media") or {}
                if isinstance(nmedia, dict) and nmedia.get("videos"):
                    quoted["quoted"]["has_video"] = True
                    v0 = (nmedia.get("videos") or [{}])[0]
                    if isinstance(v0, dict) and v0.get("url"):
                        quoted["quoted"]["direct_video_url"] = v0["url"]

        # Keep the provider object. Add the names the rest of the code already reads.
        tweet["id_str"] = str(tweet.get("id") or tweet_id)
        tweet["full_text"] = tweet.get("text") or ""
        tweet["favorite_count"] = tweet.get("likes") or 0
        tweet["retweet_count"] = tweet.get("retweets") or tweet.get("reposts") or 0
        tweet["reply_count"] = tweet.get("replies") or 0
        tweet["in_reply_to_status_id_str"] = str(parent_id) if parent_id else ""
        tweet["replying_to"] = reply_handle
        tweet["user"] = {
            "screen_name": author.get("screen_name") or "",
            "name": author.get("name") or "",
            "id_str": str(author.get("id") or ""),
            "verified": bool((author.get("verification") or {}).get("verified")),
            "profile_image_url_https": author.get("avatar_url") or "",
        }
        tweet["mediaDetails"] = media_details
        tweet["quoted_tweet"] = quoted
        return tweet
    except Exception:
        return None


# ----- isolated metadata refresh (public provider only) -----

def fetch_one_counts(tweet_id: str) -> dict | None:
    """Counts for one post, from the same provider fetch as everything else."""
    raw = fetch_public_post(tweet_id)
    if not raw or raw.get("__typename") == "TweetTombstone":
        return None
    return {
        "views": raw.get("views"),
        "likes": raw.get("favorite_count"),
        "reposts": raw.get("retweet_count"),
        "replies": raw.get("reply_count"),
    }


def set_note_line(conn, tweet_id: str, line: str, present: bool) -> None:
    """Add or remove one line of archival_note. Other lines are left as-is.
    Stores NULL when nothing remains.
    """
    if not line:
        return
    row = conn.execute("SELECT archival_note FROM posts WHERE tweet_id = ?", (tweet_id,)).fetchone()
    if not row:
        return
    existing = row["archival_note"]
    lines = [ln for ln in (existing or "").splitlines() if ln.strip()]
    if present:
        if line not in lines:
            lines.append(line)
    else:
        lines = [ln for ln in lines if ln != line]
    note = "\n".join(lines) if lines else None
    conn.execute("UPDATE posts SET archival_note = ? WHERE tweet_id = ?", (note, tweet_id))


@app.route("/update-counts/<year>/<tweet_id>", methods=["POST"])
def update_counts(year, tweet_id):
    """Refresh counts for an archived post and every post in its stored chain.
    Each ID is fetched on its own so a parent never receives a reply's counts.
    """
    if not tweet_id or not tweet_id.isdigit():
        return jsonify({"error": "invalid id"}), 400
    if not year or not year.isdigit() or len(year) != 4:
        return jsonify({"error": "invalid year"}), 400

    try:
        conn = get_db(year)
        c = conn.cursor()
        row = c.execute(
            "SELECT tweet_id, ancestors_json FROM posts WHERE tweet_id = ?",
            (tweet_id,),
        ).fetchone()
        if not row:
            conn.close()
            return jsonify({"error": "post not found"}), 404

        # IDs to update: focal + every ancestor we have stored
        ids = [tweet_id]
        ancs = []
        if row["ancestors_json"]:
            try:
                ancs = json.loads(row["ancestors_json"]) or []
            except Exception:
                ancs = []
        for a in ancs:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("tweet_id") or "")
            if not aid.isdigit():
                m = re.search(r"/status/(\d+)", a.get("url") or "")
                aid = m.group(1) if m else ""
            if aid and aid.isdigit() and aid not in ids:
                ids.append(aid)

        counts = {}
        for tid in ids:
            got = fetch_one_counts(tid)
            if got:
                counts[tid] = got

        if tweet_id not in counts:
            set_note_line(conn, tweet_id, "Count update failed", True)
            conn.commit()
            conn.close()
            return jsonify({"error": "public provider unavailable"}), 502

        # Update each existing row with its own counts only
        for tid, ac in counts.items():
            c.execute("""
                UPDATE posts SET
                    views = ?,
                    likes = COALESCE(?, likes),
                    reposts = COALESCE(?, reposts),
                    replies = COALESCE(?, replies)
                WHERE tweet_id = ?
            """, (
                int(ac["views"]) if ac["views"] is not None else None,
                int(ac["likes"]) if ac["likes"] is not None else None,
                int(ac["reposts"]) if ac["reposts"] is not None else None,
                int(ac["replies"]) if ac["replies"] is not None else None,
                tid,
            ))

        # Patch embedded ancestors so the chain display matches
        changed = False
        for a in ancs:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("tweet_id") or "")
            if not aid.isdigit():
                m = re.search(r"/status/(\d+)", a.get("url") or "")
                aid = m.group(1) if m else ""
            ac = counts.get(aid)
            if not ac:
                continue
            if ac["views"] is not None:
                a["views"] = int(ac["views"])
            if ac["likes"] is not None:
                a["likes"] = int(ac["likes"])
            if ac["reposts"] is not None:
                a["reposts"] = int(ac["reposts"])
            if ac["replies"] is not None:
                a["replies"] = int(ac["replies"])
            changed = True
        if changed:
            c.execute("UPDATE posts SET ancestors_json = ? WHERE tweet_id = ?",
                      (json.dumps(ancs), tweet_id))

        set_note_line(conn, tweet_id, "Count update failed", False)
        conn.commit()
        conn.close()
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    clean = {}
    for tid, ac in counts.items():
        clean[tid] = {
            "views": int(ac["views"]) if ac["views"] is not None else None,
            "likes": int(ac["likes"]) if ac["likes"] is not None else None,
            "reposts": int(ac["reposts"]) if ac["reposts"] is not None else None,
            "replies": int(ac["replies"]) if ac["replies"] is not None else None,
        }
    return jsonify({"ok": True, "counts": clean})


def post_from_client(data: dict) -> dict:
    """Normalize a client-extracted post into the canonical Post shape."""
    if not isinstance(data, dict):
        return {}
    return {
        "url": data.get("url") or "",
        "timestamp": data.get("timestamp") or "",
        "text": data.get("text") or "",
        "display_name": data.get("display_name") or "",
        "username": data.get("username") or "",
        "verified": bool(data.get("verified")),
        "verified_type": data.get("verified_type") or None,
        "affiliate_badges": data.get("affiliate_badges") or [],
        "avatar_url": data.get("avatar_url") or "",
        "image_urls": data.get("image_urls") or [],
        "has_video": bool(data.get("has_video")),
        "video_thumb_url": data.get("video_thumb_url") or "",
        "video_duration": data.get("video_duration"),
        "direct_video_url": data.get("direct_video_url") or "",
        "replies": data.get("replies") or 0,
        "reposts": data.get("reposts") or 0,
        "likes": data.get("likes") or 0,
        "views": data.get("views") or 0,
        "quoted": data.get("quoted"),
        "poll": data.get("poll"),
        "card": data.get("card"),
        "note": data.get("note"),
        "community_note": data.get("community_note"),
        "unavailable": data.get("unavailable"),
        "translated_from": data.get("translated_from") or "",
        "original_text": data.get("original_text") or "",
    }


def poll_from_provider(raw: dict) -> dict | None:
    """Parse a poll from the provider card, if present.
    Returns {options: [{label, percent}], total_votes} or None.
    """
    if not raw or not isinstance(raw, dict):
        return None
    card = raw.get("card")
    if not isinstance(card, dict):
        return None
    name = (card.get("name") or "").lower()
    # Only real poll cards (poll2choice_text_only, poll3choice_image, etc.)
    if not re.match(r"^poll\d*choice", name):
        return None
    bv = card.get("binding_values") or {}
    if not isinstance(bv, dict):
        return None

    def _str(key: str) -> str:
        v = bv.get(key)
        if isinstance(v, dict):
            return str(v.get("string_value") or "")
        return str(v or "")

    options = []
    total = 0
    for i in range(1, 5):
        label = _str(f"choice{i}_label").strip()
        if not label:
            continue
        try:
            count = int(_str(f"choice{i}_count") or "0")
        except ValueError:
            count = 0
        total += count
        options.append({"label": label, "percent": None, "_count": count})

    if len(options) < 2:
        return None

    if total > 0:
        for o in options:
            o["percent"] = round(o["_count"] * 100.0 / total, 1)
    for o in options:
        o.pop("_count", None)

    return {"options": options, "total_votes": str(total) if total else None}


def counts_from_provider(raw: dict | None, fallback: dict | None = None) -> dict:
    """Likes/reposts/replies from the public provider, else fallback. Views may be null on older posts."""
    fb = fallback or {}
    if not isinstance(raw, dict):
        return {
            "likes": fb.get("likes") or 0,
            "reposts": fb.get("reposts") or 0,
            "replies": fb.get("replies") or 0,
        }
    def pick(key, fb_key):
        v = raw.get(key)
        return v if v is not None else (fb.get(fb_key) or 0)
    return {
        "likes": pick("favorite_count", "likes"),
        "reposts": pick("retweet_count", "reposts"),
        "replies": pick("conversation_count", "replies"),
    }


def post_from_provider(raw: dict) -> dict | None:
    """Convert a public-provider post into the canonical Post shape."""
    if not raw or not isinstance(raw, dict):
        return None
    user = raw.get("user") or {}
    screen = user.get("screen_name") or ""
    qid = str(raw.get("id_str") or raw.get("id") or "")
    if not qid or not screen:
        return None

    image_urls = []
    video_url = None
    video_thumb = None
    video_duration = None
    has_video = False

    def consider_media(m):
        nonlocal video_url, video_thumb, video_duration, has_video
        if not isinstance(m, dict):
            return
        mtype = (m.get("type") or "").lower()
        if mtype == "photo":
            u = m.get("media_url_https") or m.get("url")
            if u and u not in image_urls:
                image_urls.append(u)
        elif mtype in ("video", "animated_gif"):
            has_video = True
            if not video_thumb:
                video_thumb = m.get("media_url_https") or m.get("url")
            vi = m.get("video_info") or {}
            if vi.get("duration_millis") and video_duration is None:
                try:
                    video_duration = int(vi["duration_millis"]) // 1000
                except Exception:
                    pass
            variants = vi.get("variants") or []
            mp4s = [v for v in variants if isinstance(v, dict) and v.get("content_type") == "video/mp4" and v.get("url")]
            if mp4s:
                mp4s.sort(key=lambda v: v.get("bitrate") or 0, reverse=True)
                if not video_url:
                    video_url = mp4s[0]["url"]

    vid = raw.get("video")
    if isinstance(vid, dict):
        consider_media(vid)
        if not video_thumb:
            video_thumb = vid.get("poster")
        if vid.get("durationMs") and video_duration is None:
            try:
                video_duration = int(vid["durationMs"]) // 1000
            except Exception:
                pass
        variants = vid.get("variants") or []
        mp4s = [v for v in variants if isinstance(v, dict) and v.get("content_type") == "video/mp4" and v.get("src")]
        if mp4s and not video_url:
            mp4s.sort(key=lambda v: v.get("bitrate") or 0, reverse=True)
            video_url = mp4s[0]["src"]
            has_video = True

    for m in (raw.get("mediaDetails") or []) + (raw.get("photos") or []):
        consider_media(m)

    if not has_video and (raw.get("video") or any(
        isinstance(m, dict) and (m.get("type") or "").lower() in ("video", "animated_gif")
        for m in (raw.get("mediaDetails") or [])
    )):
        has_video = True

    text = raw.get("text") or ""
    card = None
    counts = counts_from_provider(raw)

    return {
        "url": f"https://x.com/{screen}/status/{qid}",
        "timestamp": raw.get("created_at") or "",
        "text": text,
        "display_name": user.get("name") or screen,
        "username": screen,
        "verified": bool(user.get("verified") or user.get("is_blue_verified")),
        "verified_type": None,
        "affiliate_badges": [],
        "avatar_url": user.get("profile_image_url_https") or "",
        "image_urls": image_urls,
        "has_video": has_video,
        "video_thumb_url": video_thumb or "",
        "video_duration": video_duration,
        "direct_video_url": video_url or "",
        "replies": counts["replies"],
        "reposts": counts["reposts"],
        "likes": counts["likes"],
        "views": 0,
        "quoted": None,
        "poll": poll_from_provider(raw),
        "card": card,
        "note": None,
        "community_note": None,
        "unavailable": None,
        "translated_from": "",
        "original_text": "",
    }


def ancestor_ids_from_provider(tweet_id: str, max_depth: int = 20) -> tuple[list[str], bool]:
    """Return (parent tweet IDs oldest-first, incomplete).
    incomplete is True only when we know the post is a reply but cannot
    retrieve its parent (provider failure, tombstone, missing parent ID).
    Original posts (no parent) are never marked incomplete.
    """
    ids = []
    seen = set()
    current = tweet_id
    incomplete = False
    is_reply = False

    for _ in range(max_depth):
        if not current or current in seen:
            break
        seen.add(current)

        syn = fetch_public_post(current)
        if not syn:
            # Only mark incomplete if we already know this is a reply
            # or if this is the starting tweet and we cannot confirm it has no parent
            if is_reply or current == tweet_id:
                incomplete = True
            break

        # Tombstone / redacted
        if syn.get("__typename") == "TweetTombstone" or syn.get("tombstone") is not None:
            if is_reply or current == tweet_id:
                incomplete = True
            break

        parent = syn.get("parent")
        parent_id = str(syn.get("in_reply_to_status_id_str") or "")

        if isinstance(parent, dict) and (parent.get("id_str") or parent.get("id")):
            parent_id = str(parent.get("id_str") or parent.get("id") or parent_id)

        # Detect if the current tweet is itself a reply
        if current == tweet_id and parent_id:
            is_reply = True

        if not parent_id or parent_id in seen:
            # Normal end of chain (original post or end of thread)
            break

        ids.insert(0, parent_id)
        current = parent_id

    # Final rule: only incomplete if it was a reply and we got no parents
    if is_reply and not ids:
        incomplete = True
    elif not is_reply:
        incomplete = False

    return ids, incomplete





def apply_article_preview(obj: dict, raw: dict) -> None:
    """If the provider has an article object, attach a compact preview.
    Used for quotes and ancestors. Does not pollute image_urls or card.
    """
    if not obj or not isinstance(obj, dict) or not isinstance(raw, dict):
        return
    article = raw.get("article")
    if not isinstance(article, dict):
        return
    title = (article.get("title") or "").strip()
    preview = (article.get("preview_text") or "").strip()
    cover = ""
    cm = article.get("cover_media") or {}
    mi = cm.get("media_info") or {}
    cover = mi.get("original_img_url") or mi.get("url") or ""
    obj["article_preview"] = {
        "title": title,
        "snippet": preview,
        "cover": cover,
        "username": obj.get("username") or "",
        "display_name": obj.get("display_name") or "",
        "avatar_url": obj.get("avatar_url") or "",
    }
    # Clear the generic fields that would cause duplicate images/cards
    obj["image_urls"] = []
    obj["card"] = None
    obj["text"] = preview or title

def set_article_card(obj: dict, article: dict) -> None:
    """One article link: the real cover, title, description. Not a body image, not a second preview."""
    if not obj or not isinstance(article, dict) or not article.get("title"):
        return
    card = obj.get("card") if isinstance(obj.get("card"), dict) else {}
    cm = article.get("cover_media") or {}
    mi = cm.get("media_info") or {}
    image = mi.get("original_img_url") or mi.get("url") or card.get("image") or ""
    obj["card"] = {
        "title": article.get("title") or "",
        "url": card.get("url") or obj.get("url") or "",
        "image": image,
        "description": article.get("preview_text") or "",
    }
    obj["article_preview"] = None
    # Drop any body image that is the same picture as the cover (by media id, not exact URL).
    if image:
        cid = media_id(image)
        obj["image_urls"] = [
            u for u in (obj.get("image_urls") or [])
            if isinstance(u, str) and media_id(u) != cid
        ]


def enrich_post(obj: dict, parent_tweet_id: str = "") -> None:
    """Fill gaps on a post-like object (main, quote, or ancestor) after construction.
    DOM data is left untouched except for fields where the public provider is preferred
    (poll, username, display_name, verified). Other gaps are filled as before.
    """
    if not obj or not isinstance(obj, dict):
        return

    url = obj.get("url") or ""
    m = re.search(r"/status/(\d+)", url)
    tweet_id = m.group(1) if m else None
    syn = fetch_public_post(tweet_id) if tweet_id else None

    if syn and isinstance(syn.get("article"), dict):
        art = syn["article"]
        # A real article post gets the preview. A link card only gets title and description.
        if obj.get("is_article"):
            apply_article_preview(obj, syn)
        else:
            set_article_card(obj, art)

    # Original text when the DOM showed a translation indicator
    if obj.get("translated_from") and not obj.get("original_text"):
        if syn and isinstance(syn, dict) and syn.get("text"):
            obj["original_text"] = syn["text"]

    # Reply context is data, not part of the body.
    if syn and isinstance(syn, dict) and not obj.get("replying_to"):
        replying = syn.get("replying_to")
        handle = ""
        if isinstance(replying, str):
            handle = replying.lstrip("@")
        elif isinstance(replying, dict):
            handle = (replying.get("screen_name") or "").lstrip("@")
        if handle:
            obj["replying_to"] = handle

    # Fill identity only when the client did not already capture it.
    # Overwriting a quote author from a fetched URL can replace the middle
    # quote's author with the nested video's author.
    if syn and isinstance(syn, dict):
        user = syn.get("user") or {}
        screen = user.get("screen_name") or ""
        if screen and not obj.get("username"):
            obj["username"] = screen
        name = user.get("name")
        if name and not obj.get("display_name"):
            obj["display_name"] = name
        if not obj.get("verified") and ("verified" in user or "is_blue_verified" in user):
            obj["verified"] = bool(user.get("verified") or user.get("is_blue_verified"))
        poll = poll_from_provider(syn)
        if poll:
            obj["poll"] = poll
        else:
            # Provider is authoritative: drop any client-scraped poll
            # when the tweet has no poll card.
            obj["poll"] = None

        # Media gaps from the same fetch. Do not overwrite client media.
        syn_post = post_from_provider(syn)
        if syn_post and not obj.get("article_preview") and not (isinstance(obj.get("card"), dict) and obj["card"].get("image")):
            if not obj.get("image_urls") and syn_post.get("image_urls"):
                obj["image_urls"] = syn_post["image_urls"]
            thumb = obj.get("video_thumb_url")
            if not (isinstance(thumb, str) and thumb.startswith("http")) and syn_post.get("video_thumb_url"):
                obj["video_thumb_url"] = syn_post["video_thumb_url"]
            if not obj.get("has_video") and syn_post.get("has_video"):
                obj["has_video"] = True
            if not obj.get("direct_video_url") and syn_post.get("direct_video_url"):
                obj["direct_video_url"] = syn_post["direct_video_url"]
            if syn_post.get("video_duration") is not None:
                obj["video_duration"] = syn_post["video_duration"]

    # quote = the quoted post. quote.quote = the quote inside that, one level deeper.
    quote = obj.get("quoted")
    if isinstance(quote, dict) and not quote.get("url") and parent_tweet_id:
        enrich_quote_from_provider(quote, parent_tweet_id)
    if isinstance(quote, dict):
        qid = ""
        qm = re.search(r"/status/(\d+)", quote.get("url") or "")
        if qm:
            qid = qm.group(1)
        qsyn = fetch_public_post(qid) if qid else None
        if qsyn:
            # Translation on the quote itself, or inherited from a translated page.
            if (quote.get("translated_from") or obj.get("translated_from")) and not quote.get("original_text"):
                if qsyn.get("text"):
                    quote["original_text"] = qsyn["text"]
                    quote["translated_from"] = quote.get("translated_from") or obj.get("translated_from") or "unknown"
            article = qsyn.get("article")
            if isinstance(article, dict):
                set_article_card(quote, article)
        enrich_post(quote, qid or parent_tweet_id)

    # Tombstoned replies: provider text may start with @handle. Strip it here so
    # quoted and nested tombstones are covered, not only ancestors. Isolated in
    # strip_reply_prefix; delete that function and this call to remove the behavior.
    if syn and isinstance(obj.get("unavailable"), dict) and obj["unavailable"].get("unavailable"):
        body = obj.get("text") or ""
        if not body or is_tombstone_text(body):
            body = syn.get("text") or ""
        obj["text"] = strip_reply_prefix(body, syn)


def tombstone_message(raw: dict | None) -> str:
    """Best tombstone message from a provider result, or empty string."""
    if not isinstance(raw, dict):
        return ""
    t = raw.get("tombstone")
    if isinstance(t, str) and t.strip():
        return t.strip()
    if isinstance(t, dict):
        for k in ("text", "message", "richText"):
            v = t.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, dict) and isinstance(v.get("text"), str):
                return v["text"].strip()
    return ""


def is_tombstone_text(text: str) -> bool:
    if not text:
        return False
    return bool(re.search(
        r"visibility\s+limited|this\s+post\s+is\s+unavailable|this\s+post\s+has\s+been\s+withheld|"
        r"you.?re\s+unable\s+to\s+view\s+this\s+post|this\s+post\s+was\s+deleted",
        text, re.I,
    ))



def strip_reply_prefix(text: str, raw: dict | None) -> str:
    """ISOLATED. Provider reply text often starts with @handle.

    Reply context is stored in replying_to and rendered separately, so a
    matching leading @handle is removed from the body. Delete this function
    and its call sites to restore provider text verbatim.
    """
    if not text or not isinstance(raw, dict):
        return text or ""
    replying = raw.get("replying_to")
    handle = ""
    if isinstance(replying, str):
        handle = replying.lstrip("@")
    elif isinstance(replying, dict):
        handle = (replying.get("screen_name") or "").lstrip("@")
    if not handle:
        return text
    return re.sub(rf"^@{re.escape(handle)}\s*", "", text, count=1, flags=re.I)


def build_ancestors(tweet_id: str, client_map: dict) -> tuple[list[dict], bool]:
    """Build the ancestor list. Client data wins completely for any ID it has; else the public provider.
    Returns (ancestors, chain_incomplete).
    """
    ancestors = []
    ids, incomplete = ancestor_ids_from_provider(tweet_id)
    for aid in ids:
        client = client_map.get(aid) if isinstance(client_map, dict) else None
        if isinstance(client, dict) and client.get("url"):
            post = post_from_client(client)
            # A visibility tombstone is not the post. Keep the warning, use the real body.
            if is_tombstone_text(post.get("text") or ""):
                # Provider message if present. Client text only when the client
                # already sent a dedicated unavailable.reason (from the leaf detector).
                # Never promote the raw post body to the reason.
                syn = fetch_public_post(aid)
                client_unavail = post.get("unavailable") if isinstance(post.get("unavailable"), dict) else {}
                client_reason = (client_unavail.get("reason") or "").strip()
                reason = tombstone_message(syn) or client_reason or "Visibility limited"
                recovered = strip_reply_prefix((syn.get("text") or "") if syn else "", syn)
                post["text"] = recovered
                post["unavailable"] = {"unavailable": True, "reason": reason}
        else:
            syn = fetch_public_post(aid)
            post = post_from_provider(syn) if syn else None
            if not post:
                incomplete = True
                continue
        post["tweet_id"] = aid
        ancestors.append(post)
    return ancestors, incomplete


def enrich_quote_from_provider(quoted: dict, main_tweet_id: str) -> None:
    """If the quote is missing its URL, fill it (and basic fields) from the public provider."""
    if not quoted or not isinstance(quoted, dict) or quoted.get("url"):
        return
    syn = fetch_public_post(main_tweet_id)
    if not syn:
        return
    qt = syn.get("quoted_tweet")
    if not qt or not isinstance(qt, dict):
        return
    qid = str(qt.get("id_str") or qt.get("id") or "")
    user = qt.get("user") or {}
    screen = user.get("screen_name") or ""
    if qid and screen:
        quoted["url"] = f"https://x.com/{screen}/status/{qid}"
    details = qt.get("mediaDetails") or []
    for m in details:
        if isinstance(m, dict) and (m.get("type") or "").lower() == "video":
            quoted["has_video"] = True
            variants = ((m.get("video_info") or {}).get("variants") or [])
            if variants and isinstance(variants[0], dict) and variants[0].get("url"):
                quoted["direct_video_url"] = variants[0]["url"]
            break
    nested = qt.get("quoted")
    if isinstance(nested, dict) and nested.get("has_video") and not quoted.get("quoted"):
        quoted["quoted"] = nested
    if not quoted.get("text") and qt.get("text"):
        quoted["text"] = qt["text"]
    if not quoted.get("username") and screen:
        quoted["username"] = screen
    if not quoted.get("display_name") and user.get("name"):
        quoted["display_name"] = user["name"]


# ---------- 6. Routes ----------

@app.route("/ancestor-ids")
def ancestor_ids():
    """Return true parent IDs for a tweet (oldest-first). Used by the client to expand only real parents."""
    tweet_id = (request.args.get("id") or "").strip()
    if not tweet_id.isdigit():
        return jsonify({"ids": []})
    ids, _ = ancestor_ids_from_provider(tweet_id)
    return jsonify({"ids": ids})


@app.route("/update-ytdlp", methods=["POST"])
def update_ytdlp():
    try:
        # Download if missing
        if not os.path.isfile(YTDLP):
            url = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
            r = requests.get(url, timeout=60)
            r.raise_for_status()
            with open(YTDLP, "wb") as f:
                f.write(r.content)
            return jsonify({
                "status": "ok",
                "output": "yt-dlp.exe was missing — downloaded the latest version."
            })

        # Otherwise update in place
        result = subprocess.run(
            [YTDLP, "-U"],
            capture_output=True, text=True, timeout=60
        )
        output = (result.stdout or "") + (result.stderr or "")
        return jsonify({
            "status": "ok" if result.returncode == 0 else "error",
            "output": output.strip() or "Update finished."
        })
    except Exception as e:
        return jsonify({"status": "error", "output": str(e)}), 500


@app.route("/save-cookies", methods=["POST"])
def save_cookies():
    """Write the Netscape cookies.txt sent by the extension."""
    data = request.get_data(as_text=True)
    if not data or not data.strip():
        return jsonify({"error": "empty body"}), 400
    try:
        with open(COOKIES, "w", encoding="utf-8") as f:
            f.write(data)
        return jsonify({"status": "ok", "path": COOKIES})
    except Exception as e:
        return jsonify({"error": str(e)}), 500



@app.route("/archive-article", methods=["POST"])
def archive_article():
    """Dedicated path for full X Article posts.
    Expects structured content: [{type: text|image, ...}] plus metadata.
    """
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "No JSON body"}), 400

    url = data.get("url") or ""
    m = re.search(r"(?:x|twitter)\.com/([^/]+)/status/(\d+)", url)
    if not m:
        return jsonify({"error": "Invalid article URL"}), 400
    username, tweet_id = m.group(1), m.group(2)

    timestamp = data.get("timestamp") or ""
    year = timestamp[:4] if timestamp and len(timestamp) >= 4 and timestamp[:4].isdigit() else str(datetime.now().year)
    ensure_db(year)

    # Localize avatar
    avatar_url = data.get("avatar_url") or ""
    avatar_bytes = download_file(avatar_url, timeout=10) if avatar_url else None
    avatar_path = save_avatar(avatar_bytes, year) if avatar_bytes else None
    if avatar_path:
        fname = avatar_path.split("/")[-1]
        media_refs_avatar = [(fname, "avatar", "article", tweet_id)]
    else:
        media_refs_avatar = []

    # Localize content images and build content_json with local paths
    content_in = data.get("content") or []
    if not isinstance(content_in, list):
        content_in = []
    content_out = []
    media_refs = list(media_refs_avatar)
    cover_path = None
    for block in content_in:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            content_out.append({
                "type": "text",
                "text": block.get("text") or "",
                "block": block.get("block") or "unstyled",
                "runs": block.get("runs") or [],
            })
        elif block.get("type") == "video":
            src = block.get("url") or ""
            poster = block.get("poster") or ""
            size = "small" if data.get("minimal") else "orig"
            local_poster = get_shared_image(poster, year, size=size) if poster else None
            local_video = None
            if src and not data.get("minimal"):
                # Download video file
                vobj = {"direct_video_url": src, "url": url}
                local_video = attach_video_to_obj(vobj, year, skip=bool(data.get("minimal")))
            content_out.append({
                "type": "video",
                "url": local_video or src,
                "poster": local_poster or poster,
            })
            if local_poster:
                fname = local_poster.split("/")[-1]
                media_refs.append((fname, "image", "article", tweet_id))
            if local_video:
                vfname = local_video.split("/")[-1]
                media_refs.append((vfname, "video", "article", tweet_id))
        elif block.get("type") == "image":
            src = block.get("url") or ""
            size = "small" if data.get("minimal") else "orig"
            local = get_shared_image(src, year, size=size) if src else None
            if local:
                content_out.append({"type": "image", "url": local})
                fname = local.split("/")[-1]
                media_refs.append((fname, "image", "article", tweet_id))

    # Cover is only a real banner, never the first image inside the article.
    if not cover_path and data.get("cover_url"):
        size = "small" if data.get("minimal") else "orig"
        local = get_shared_image(data["cover_url"], year, size=size)
        if local:
            cover_path = local
            fname = local.split("/")[-1]
            media_refs.append((fname, "image", "article", tweet_id))
    # One fetch for the cover and the counts.
    syn = fetch_public_post(tweet_id)
    if not cover_path and syn and isinstance(syn.get("article"), dict):
        art = syn["article"]
        cm = art.get("cover_media") or {}
        mi = cm.get("media_info") or {}
        cover = mi.get("original_img_url") or mi.get("url") or art.get("cover_image_url") or ""
        if cover:
            size = "small" if data.get("minimal") else "orig"
            local = get_shared_image(cover, year, size=size)
            if local:
                cover_path = local
                fname = local.split("/")[-1]
                media_refs.append((fname, "image", "article", tweet_id))

    preview_text = (data.get("preview_text") or "")[:280]
    title = data.get("title") or ""

    # Prefer provider counts (immune to liked/reposted button state). Views stay client-side.
    counts = counts_from_provider(syn, {
        "likes": data.get("likes") or 0,
        "reposts": data.get("reposts") or 0,
        "replies": data.get("replies") or 0,
    })
    likes, reposts, replies = counts["likes"], counts["reposts"], counts["replies"]

    conn = get_db(year)
    try:
        c = conn.cursor()
        c.execute("""
            INSERT INTO articles
              (tweet_id, username, url, timestamp, title, content_json, cover_path, preview_text,
               replies, reposts, likes, views, archived_at, display_name, verified, verified_type, avatar_path, minimal)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tweet_id) DO UPDATE SET
              username = excluded.username,
              url = excluded.url,
              timestamp = excluded.timestamp,
              title = excluded.title,
              content_json = excluded.content_json,
              cover_path = excluded.cover_path,
              preview_text = excluded.preview_text,
              replies = excluded.replies,
              reposts = excluded.reposts,
              likes = excluded.likes,
              views = excluded.views,
              archived_at = excluded.archived_at,
              display_name = excluded.display_name,
              verified = excluded.verified,
              verified_type = excluded.verified_type,
              avatar_path = excluded.avatar_path,
              minimal = excluded.minimal
        """, (
            tweet_id, username, url, timestamp, title,
            json.dumps(content_out), cover_path, preview_text,
            replies, reposts, likes, data.get("views") or 0,
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            data.get("display_name") or username,
            1 if data.get("verified") else 0,
            data.get("verified_type"),
            avatar_path,
            1 if data.get("minimal") else 0,
        ))

        # Capture old media files before replacing refs
        old_files = set()
        for row in c.execute(
            "SELECT file_path FROM media_refs WHERE tweet_id = ? AND owner_kind = 'article'",
            (tweet_id,),
        ):
            if row[0]:
                old_files.add(row[0])

        # Replace media refs for this article
        c.execute("DELETE FROM media_refs WHERE tweet_id = ? AND owner_kind = 'article'", (tweet_id,))
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        new_files = set()
        for fname, mtype, okind, okey in media_refs:
            c.execute("""
                INSERT OR IGNORE INTO media_refs
                  (file_path, tweet_id, media_type, owner_kind, owner_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (fname, tweet_id, mtype, okind, okey, now))
            new_files.add(fname)

        # Remove files no longer referenced (e.g. full -> minimal re-archive)
        delete_unreferenced_media(year, old_files - new_files, conn)

        conn.commit()
        return jsonify({"status": "ok", "year": year, "tweet_id": tweet_id})
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()



def ensure_quoted(post: dict, tweet_id: str, depth: int = 0) -> None:
    """Recover a missing quote, then assign tombstones by tweet ID.

    The client only extracts candidate text. This function decides ownership:
    the quoted ID's tombstone goes on the quote, the post's own on the post.
    Both can be set. A client tombstone is moved to the quote only when the
    post's own ID is not a tombstone and its text is not one either.
    """
    if not isinstance(post, dict) or not tweet_id:
        return
    syn = fetch_public_post(tweet_id)
    if not post.get("quoted") and syn and isinstance(syn.get("quoted_tweet"), dict):
        qpost = post_from_provider(syn["quoted_tweet"])
        if qpost:
            post["quoted"] = qpost
    quoted = post.get("quoted")
    if not isinstance(quoted, dict):
        return
    qm = re.search(r"/status/(\d+)", quoted.get("url") or "")
    qid = qm.group(1) if qm else ""
    qsyn = fetch_public_post(qid) if qid else None
    quote_is_tomb = bool(qsyn and (qsyn.get("__typename") == "TweetTombstone" or tombstone_message(qsyn)))
    main_is_tomb = bool(syn and (syn.get("__typename") == "TweetTombstone" or tombstone_message(syn)))
    unavail = post.get("unavailable") if isinstance(post.get("unavailable"), dict) else None
    if quote_is_tomb:
        reason = tombstone_message(qsyn) or (unavail.get("reason") if unavail else "") or "Visibility limited"
        quoted["unavailable"] = {"unavailable": True, "reason": reason}
        body = quoted.get("text") or ""
        if not body or is_tombstone_text(body):
            body = (qsyn.get("text") or "") if qsyn else ""
        quoted["text"] = strip_reply_prefix(body, qsyn)
        if not main_is_tomb:
            post["unavailable"] = None
    elif unavail and unavail.get("unavailable") and not main_is_tomb and not is_tombstone_text(post.get("text") or ""):
        if not quoted.get("unavailable"):
            quoted["unavailable"] = unavail
        post["unavailable"] = None
    # One nested level (quote of a quote), same ownership and strip rules.
    if depth < 1 and qid:
        ensure_quoted(quoted, qid, depth + 1)


@app.route("/archive", methods=["POST"])
def archive_post():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "No JSON body"}), 400

    url = data.get("url") or ""
    match = re.search(r"(?:x|twitter)\.com/([^/]+)/status/(\d+)", url)
    if not match:
        return jsonify({"error": "Invalid tweet URL"}), 400

    username_from_url, tweet_id = match.group(1), match.group(2)

    # Client map of posts it could see (for translations + richer media on visible ancestors).
    visible_posts = data.get("visible_posts") or {}
    if not isinstance(visible_posts, dict):
        visible_posts = {}

    # Public provider owns the chain; client data wins completely for any ID it has.
    # incomplete-chain (isolated): flag only, display is "Parent missing" in the note.
    ancestors, chain_incomplete = build_ancestors(tweet_id, visible_posts)

    # Main post always comes from the client (DOM fidelity for text, notes, etc.).
    main_post = post_from_client(data)

    # Recover missing quotes and fix tombstone ownership by ID, for the main
    # post and for every ancestor (so a reply's parent keeps its quote).
    ensure_quoted(main_post, tweet_id)
    for anc in ancestors:
        anc_id = ""
        am = re.search(r"/status/(\d+)", anc.get("url") or "")
        if am:
            anc_id = am.group(1)
        if anc_id:
            ensure_quoted(anc, anc_id)

    # One enrichment pass: provider fetch, gaps, article preview, and quote.quote.
    enrich_post(main_post, tweet_id)
    for anc in ancestors:
        anc_id = ""
        am = re.search(r"/status/(\d+)", anc.get("url") or "")
        if am:
            anc_id = am.group(1)
        enrich_post(anc, anc_id or tweet_id)

    main_syn = fetch_public_post(tweet_id)
    counts = counts_from_provider(main_syn, main_post)
    main_post["likes"] = counts["likes"]
    main_post["reposts"] = counts["reposts"]
    main_post["replies"] = counts["replies"]
    if main_syn and isinstance(main_syn.get("article"), dict):
        main_post["is_timeline_article"] = True

    # Strip article covers from the main post (by media id, not full URL)
    def media_id(u):
        if not u:
            return ""
        base = u.split("?")[0]
        # pbs.twimg.com/media/<id> or /media/<id>.<ext>
        m = re.search(r"/media/([^./?]+)", base)
        return m.group(1) if m else base

    cover_ids = set()
    q = main_post.get("quoted")
    if isinstance(q, dict):
        ap = q.get("article_preview") or {}
        if ap.get("cover"):
            cover_ids.add(media_id(ap["cover"]))
    for anc in ancestors:
        if isinstance(anc, dict):
            ap = anc.get("article_preview") or {}
            if ap.get("cover"):
                cover_ids.add(media_id(ap["cover"]))
    if cover_ids and main_post.get("image_urls"):
        main_post["image_urls"] = [
            u for u in main_post["image_urls"]
            if media_id(u) not in cover_ids
        ]

    # Reply case: if the client put the parent article into "quoted",
    # move it to ancestors so it renders as a parent preview, not a quote frame.
    q = main_post.get("quoted")
    if isinstance(q, dict) and q.get("article_preview") and ancestors:
        # It's a reply and the quoted thing is an article — treat as parent
        ancestors.insert(0, q)
        main_post["quoted"] = None

    minimal = bool(data.get("minimal"))
    size = "small" if minimal else "orig"
    skip_video = minimal

    # Year from client timestamp when present, else current year.
    timestamp = main_post.get("timestamp") or ""
    year = str(datetime.now().year)
    if timestamp and len(timestamp) >= 4 and timestamp[:4].isdigit():
        year = timestamp[:4]

    ensure_db(year)

    # ---------- Prepare everything (downloads + mutations) before touching the DB ----------
    media_refs: list[tuple] = []  # (file_path, media_type, owner_kind, owner_key)

    # Main user avatar (always local)
    avatar_url = main_post.get("avatar_url") or ""
    avatar_bytes = download_file(avatar_url, timeout=10) if avatar_url else None
    avatar_path = save_avatar(avatar_bytes, year) if avatar_bytes else None
    if avatar_path:
        fname = avatar_path.split("/")[-1]
        media_refs.append((fname, "avatar", "main", tweet_id))

    # Avatars and card images are always localized (text-only still keeps identities and link previews)
    if isinstance(main_post.get("quoted"), dict):
        localize_avatars(main_post["quoted"], year, media_refs, "quote")
        localize_card_images(main_post["quoted"], year, media_refs, "quote")
        # Localize article preview cover if present
        ap = main_post["quoted"].get("article_preview")
        if isinstance(ap, dict):
            # Copy localized avatar into the preview
            if main_post["quoted"].get("avatar_url"):
                ap["avatar_url"] = main_post["quoted"]["avatar_url"]
            if ap.get("cover") and ap["cover"].startswith("http"):
                local = get_shared_image(ap["cover"], year)
                if local:
                    ap["cover"] = local
                    fname = local.split("/")[-1]
                    media_refs.append((fname, "image", "quote", "article_preview"))
    localize_card_images(main_post, year, media_refs, "main")
    # Localize timeline article cover
    ap = main_post.get("article_preview")
    if isinstance(ap, dict) and ap.get("cover") and isinstance(ap["cover"], str) and ap["cover"].startswith("http"):
        local = get_shared_image(ap["cover"], year)
        if local:
            ap["cover"] = local
            fname = local.split("/")[-1]
            media_refs.append((fname, "image", "main", "article_preview"))
    for anc in ancestors:
        if isinstance(anc, dict):
            localize_avatars(anc, year, media_refs, "ancestor")
            localize_card_images(anc, year, media_refs, "ancestor")
            ap = anc.get("article_preview")
            if isinstance(ap, dict) and ap.get("cover") and isinstance(ap["cover"], str) and ap["cover"].startswith("http"):
                local = get_shared_image(ap["cover"], year)
                if local:
                    ap["cover"] = local
                    fname = local.split("/")[-1]
                    media_refs.append((fname, "image", "ancestor", "article_preview"))

    # Images / videos / thumbs (size and skip_video come from the minimal flag)
    # Drop cover duplicates so an article link does not store both a small card image and a big body image.
    strip_cover_duplicates(main_post)
    for anc in ancestors:
        strip_cover_duplicates(anc)
    localize_affiliate_badges(main_post, year, media_refs, owner_kind="main")
    if isinstance(main_post.get("quoted"), dict):
        localize_affiliate_badges(main_post["quoted"], year, media_refs, owner_kind="quote")
    localize_object_media(main_post, year, media_refs, owner_kind="main", size=size, skip_video=skip_video)
    for anc in ancestors:
        if isinstance(anc, dict):
            localize_affiliate_badges(anc, year, media_refs, owner_kind="ancestor")
        localize_object_media(anc, year, media_refs, owner_kind="ancestor", size=size, skip_video=skip_video)

    # ---------- Pull final values for the DB insert ----------
    # Main text, notes, counts, and unavailable stay as the client extracted them
    # (DOM fidelity). Identity and poll prefer the enriched values from the public provider when present.
    # Media paths and nested objects are the localized/enriched versions.
    quoted = main_post.get("quoted")
    card = main_post.get("card")
    poll = main_post.get("poll")
    note = main_post.get("note")
    community_note = main_post.get("community_note")
    unavailable = main_post.get("unavailable")
    # Prefer a structured provider tombstone message when we have one.
    # Client DOM / GraphQL text remains the fallback.
    if isinstance(unavailable, dict) and unavailable.get("unavailable"):
        # Only a real provider tombstone message may override the client reason.
        # Never use the post body.
        syn = fetch_public_post(tweet_id)
        msg = tombstone_message(syn)
        if msg:
            unavailable = {**unavailable, "reason": msg}
    verified_type = main_post.get("verified_type") or None
    affiliate_badges = main_post.get("affiliate_badges") or []

    username = main_post.get("username") or username_from_url
    display_name = main_post.get("display_name") or ""
    verified = 1 if main_post.get("verified") else 0
    text = main_post.get("text") or ""
    replies = main_post.get("replies") or 0
    reposts = main_post.get("reposts") or 0
    likes = main_post.get("likes") or 0
    views = main_post.get("views") or 0

    # ---------- Short DB transaction ----------
    quoted_json = json.dumps(quoted) if quoted else None
    poll_json = json.dumps(poll) if poll else None
    ancestors_json = json.dumps(ancestors) if ancestors else None
    affiliate_badges_json = json.dumps(affiliate_badges) if affiliate_badges else None
    card_json = json.dumps(card) if card else None
    note_json = json.dumps(note) if note else None
    article_preview_json = None
    if main_post.get("is_timeline_article") and main_post.get("article_preview"):
        article_preview_json = json.dumps(main_post["article_preview"])
    community_note_json = json.dumps(community_note) if community_note else None
    unavailable_json = json.dumps(unavailable) if unavailable else None
    archived_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn = get_db(year)
    c = conn.cursor()

    # Snapshot profile on the post; refresh it on re-archive
    c.execute(
        """
        INSERT INTO posts
          (tweet_id, username, url, timestamp, text, replies, reposts, likes, views,
           quoted_json, poll_json, ancestors_json, affiliate_badges_json, card_json, note_json,
           community_note_json, unavailable_json, archived_at, display_name, verified, verified_type, avatar_path,
           original_text, translated_from, minimal, video_duration, chain_incomplete, is_article, article_preview_json,
           replying_to)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tweet_id) DO UPDATE SET
          username = excluded.username,
          url = excluded.url,
          timestamp = excluded.timestamp,
          text = excluded.text,
          replies = excluded.replies,
          reposts = excluded.reposts,
          likes = excluded.likes,
          views = excluded.views,
          quoted_json = excluded.quoted_json,
          poll_json = excluded.poll_json,
          ancestors_json = excluded.ancestors_json,
          affiliate_badges_json = excluded.affiliate_badges_json,
          card_json = excluded.card_json,
          note_json = excluded.note_json,
          community_note_json = excluded.community_note_json,
          unavailable_json = excluded.unavailable_json,
          archived_at = excluded.archived_at,
          display_name = excluded.display_name,
          verified = excluded.verified,
          verified_type = excluded.verified_type,
          avatar_path = excluded.avatar_path,
          original_text = excluded.original_text,
          translated_from = excluded.translated_from,
          minimal = excluded.minimal,
          video_duration = excluded.video_duration,
          chain_incomplete = excluded.chain_incomplete,
          is_article = excluded.is_article,
          article_preview_json = excluded.article_preview_json,
          replying_to = excluded.replying_to
        """,
        (tweet_id, username, url, timestamp, text, replies, reposts, likes, views,
         quoted_json, poll_json, ancestors_json, affiliate_badges_json, card_json, note_json,
         community_note_json, unavailable_json, archived_at, display_name or None, verified, verified_type, avatar_path,
         main_post.get("original_text") or "", main_post.get("translated_from") or "",
         1 if minimal else 0, main_post.get("video_duration"),
         1 if chain_incomplete else 0,
         1 if (data.get("is_article") or main_post.get("is_timeline_article")) else 0,
         article_preview_json, main_post.get("replying_to") or None),
    )

    # Capture old media files for this post before replacing refs
    old_files = set()
    for row in c.execute(
        "SELECT file_path FROM media_refs WHERE tweet_id = ? AND owner_kind != 'article'",
        (tweet_id,),
    ):
        if row[0]:
            old_files.add(row[0])

    # Replace this post's refs only. Article files belong to the article.
    c.execute("DELETE FROM media_refs WHERE tweet_id = ? AND owner_kind != 'article'", (tweet_id,))
    now = archived_at
    new_files = set()
    for fname, mtype, okind, okey in media_refs:
        c.execute(
            """INSERT OR IGNORE INTO media_refs
               (file_path, tweet_id, media_type, owner_kind, owner_key, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (fname, tweet_id, mtype, okind, okey, now),
        )
        new_files.add(fname)

    # Candidates: this post's refs, plus deterministic video names for this
    # post and its quotes. A video file is named vid_<id>.mp4 even if an
    # older save never wrote the ref.
    def add_video_candidate(obj):
        if not isinstance(obj, dict):
            return
        m = re.search(r"/status/(\d+)", obj.get("url") or "")
        if m:
            old_files.add(f"vid_{m.group(1)}.mp4")
        if isinstance(obj.get("quoted"), dict):
            add_video_candidate(obj["quoted"])
    add_video_candidate(main_post)
    for anc in ancestors:
        add_video_candidate(anc)

    # One rule: delete a candidate that nothing still references.
    delete_unreferenced_media(year, old_files - new_files, conn)

    # A successful re-archive clears a stale count-update failure.
    set_note_line(conn, tweet_id, "Count update failed", False)

    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "tweet_id": tweet_id, "year": year}), 200


@app.route("/")
def index():
    years = available_years()
    selected = request.args.get("year") or (years[0] if years else "")
    template_path = os.path.join(TEMPLATE_DIR, "index.html")
    if not os.path.isfile(template_path):
        return (
            f"<h1>Template missing</h1>"
            f"<p>Expected: {template_path}</p>"
            f"<p>Make sure the <code>templates</code> folder (containing index.html) "
            f"sits next to server.py.</p>",
            500,
        )
    return render_template("index.html", years=years, selected=selected)


@app.route("/api/posts")
def api_posts():
    year = request.args.get("year", "")
    if not year or not os.path.exists(db_path(year)):
        return jsonify({"posts": [], "has_more": False})

    q = request.args.get("q", "").strip()
    sort = request.args.get("sort", "desc")
    archived_order = request.args.get("archived_order", "1") != "0"
    month = request.args.get("month", "").strip()
    offset = max(0, int(request.args.get("offset", 0)))
    order = "DESC" if sort != "asc" else "ASC"
    sort_col = "archived_at" if archived_order else "timestamp"

    conn = get_db(year)

    # Month filter uses the same column as ordering
    month_clause = ""
    month_params = []
    if month and len(month) == 2 and month.isdigit():
        prefix = f"{year}-{month}"
        month_clause = f"AND {sort_col} LIKE ?"
        month_params = [prefix + "%"]

    post_where = ""
    art_where = ""
    params = []

    if q:
        like = f"%{q}%"
        post_conds = ["text LIKE ?", "username LIKE ?", "display_name LIKE ?",
                      "quoted_json LIKE ?", "ancestors_json LIKE ?", "note_json LIKE ?",
                      "card_json LIKE ?", "community_note_json LIKE ?"]
        art_conds = ["title LIKE ?", "content_json LIKE ?", "username LIKE ?",
                     "display_name LIKE ?", "preview_text LIKE ?"]
        post_where = "WHERE (" + " OR ".join(post_conds) + ")"
        art_where = "WHERE (" + " OR ".join(art_conds) + ")"
        params = [like] * 8 + [like] * 5
        if month_clause:
            post_where += " " + month_clause
            art_where += " " + month_clause
            params += month_params + month_params
    else:
        if month_clause:
            post_where = "WHERE " + month_clause.replace("AND ", "")
            art_where = "WHERE " + month_clause.replace("AND ", "")
            params = month_params + month_params

    sql = f"""
        SELECT source, tweet_id, sort_val FROM (
            SELECT 'post' AS source, tweet_id, {sort_col} AS sort_val
            FROM posts
            {post_where}
            UNION ALL
            SELECT 'article' AS source, tweet_id, {sort_col} AS sort_val
            FROM articles
            {art_where}
        )
        ORDER BY sort_val {order}, tweet_id {order}
        LIMIT ? OFFSET ?
    """
    rows = conn.execute(sql, params + [PAGE_SIZE + 1, offset]).fetchall()
    has_more = len(rows) > PAGE_SIZE
    rows = rows[:PAGE_SIZE]

    def safe_json(s):
        if not s:
            return None
        try:
            return json.loads(s)
        except Exception:
            return None

    posts = []
    for src, tid, _ in rows:
        if src == "post":
            row = conn.execute("SELECT * FROM posts WHERE tweet_id = ?", (tid,)).fetchone()
            if not row:
                continue
            media = conn.execute(
                """SELECT media_type, file_path FROM media_refs
                   WHERE tweet_id = ? AND owner_kind = 'main' AND media_type IN ('image', 'video', 'thumb')
                     AND (owner_key IS NULL OR owner_key != 'card')""",
                (tid,),
            ).fetchall()
            has_video = any(m["media_type"] == "video" for m in media)
            if has_video:
                media = [m for m in media if m["media_type"] != "thumb"]

            posts.append({
                "tweet_id": row["tweet_id"],
                "username": row["username"],
                "display_name": row["display_name"] or row["username"],
                "verified": bool(row["verified"]),
                "verified_type": row["verified_type"] if "verified_type" in row.keys() else None,
                "affiliate_badges": safe_json(row["affiliate_badges_json"]) or [],
                "url": row["url"],
                "timestamp": row["timestamp"] or "",
                "archived_at": row["archived_at"] or "",
                "text": row["text"] or "",
                "replying_to": row["replying_to"] if "replying_to" in row.keys() else "",
                "original_text": row["original_text"] or "",
                "translated_from": row["translated_from"] or "",
                "minimal": bool(row["minimal"] if "minimal" in row.keys() else 0),
                # incomplete-chain (isolated). UI maps this to "Parent missing".
                "chain_incomplete": bool(row["chain_incomplete"] if "chain_incomplete" in row.keys() else 0),
                "archival_note": row["archival_note"] if "archival_note" in row.keys() else "",
                "is_article": bool(row["is_article"] if "is_article" in row.keys() else 0),
                "video_duration": row["video_duration"] if "video_duration" in row.keys() else None,
                "replies": row["replies"] or 0,
                "reposts": row["reposts"] or 0,
                "likes": row["likes"] or 0,
                "views": row["views"] if row["views"] is not None else None,
                "avatar_path": row["avatar_path"] or "",
                "quoted": safe_json(row["quoted_json"]),
                "poll": safe_json(row["poll_json"]),
                "ancestors": safe_json(row["ancestors_json"]) or [],
                "card": safe_json(row["card_json"]),
                "note": safe_json(row["note_json"]),
                "article_preview": safe_json(row["article_preview_json"]) if "article_preview_json" in row.keys() else None,
                "community_note": safe_json(row["community_note_json"]),
                "unavailable": safe_json(row["unavailable_json"]),
                "media": [{"type": m["media_type"], "path": f"{year}/{m['file_path']}"} for m in media],
            })
        else:
            row = conn.execute("SELECT * FROM articles WHERE tweet_id = ?", (tid,)).fetchone()
            if not row:
                continue
            posts.append({
                "type": "article",
                "tweet_id": row["tweet_id"],
                "username": row["username"],
                "display_name": row["display_name"] or row["username"],
                "verified": bool(row["verified"]),
                "verified_type": row["verified_type"],
                "url": row["url"],
                "timestamp": row["timestamp"] or "",
                "archived_at": row["archived_at"] or "",
                "title": row["title"] or "",
                "content": safe_json(row["content_json"]) or [],
                "cover_path": row["cover_path"] or "",
                "preview_text": row["preview_text"] or "",
                "replies": row["replies"] or 0,
                "reposts": row["reposts"] or 0,
                "likes": row["likes"] or 0,
                "views": row["views"] if row["views"] is not None else None,
                "avatar_path": row["avatar_path"] or "",
                "minimal": bool(row["minimal"] if "minimal" in row.keys() else 0),
            })

    conn.close()
    return jsonify({"posts": posts, "has_more": has_more})


@app.route("/media/<year>/<path:filename>")
def media(year, filename):
    return send_from_directory(media_dir(year), filename)


@app.route("/delete-preview/<year>/<tweet_id>")
def delete_preview(year, tweet_id):
    if not os.path.exists(db_path(year)):
        return jsonify({"error": "not found"}), 404
    ensure_db(year)
    conn = get_db(year)
    c = conn.cursor()
    # Files referenced only by this post
    rows = c.execute(
        """
        SELECT DISTINCT file_path FROM media_refs
        WHERE tweet_id = ? AND owner_kind != 'article'
          AND file_path NOT IN (
            SELECT file_path FROM media_refs WHERE tweet_id != ? OR owner_kind = 'article'
          )
        """,
        (tweet_id, tweet_id),
    ).fetchall()
    files = [r[0] for r in rows if r[0]]
    # Include companion .dur files for any exclusive thumbs
    extra = []
    for fname in files:
        if fname.startswith("thumb_") and "." in fname:
            base = fname.rsplit(".", 1)[0]
            dur = base + ".dur"
            if dur not in files:
                extra.append(dur)
    files.extend(extra)
    conn.close()
    return jsonify({"files": files})


@app.route("/delete/<year>/<tweet_id>", methods=["POST"])
def delete_post(year, tweet_id):
    if not os.path.exists(db_path(year)):
        return jsonify({"error": "not found"}), 404
    ensure_db(year)
    conn = get_db(year)
    c = conn.cursor()

    # Candidates: files referenced by this post
    candidates = set()
    for row in c.execute(
        "SELECT file_path FROM media_refs WHERE tweet_id = ? AND owner_kind != 'article'",
        (tweet_id,),
    ):
        if row[0]:
            candidates.add(row[0])

    c.execute("DELETE FROM media_refs WHERE tweet_id = ? AND owner_kind != 'article'", (tweet_id,))

    deleted = delete_unreferenced_media(year, candidates, conn)

    c.execute("DELETE FROM posts WHERE tweet_id = ?", (tweet_id,))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "deleted_files": deleted})


@app.route("/edit-article/<year>/<tweet_id>", methods=["POST"])
def edit_article(year, tweet_id):
    if not os.path.exists(db_path(year)):
        return jsonify({"error": "not found"}), 404
    ensure_db(year)
    data = request.get_json(silent=True) or {}
    title = data.get("title")
    body = data.get("body")
    conn = get_db(year)
    if title is not None:
        conn.execute("UPDATE articles SET title = ? WHERE tweet_id = ?", (title, tweet_id))
    if body is not None:
        row = conn.execute("SELECT content_json FROM articles WHERE tweet_id = ?", (tweet_id,)).fetchone()
        old_content = []
        if row and row[0]:
            try:
                old_content = json.loads(row[0])
            except Exception:
                old_content = []
        images = [b for b in old_content if isinstance(b, dict) and b.get("type") in ("image", "video")]
        runs = data.get("runs") or [{"text": body, "bold": False, "italic": False, "strike": False}]
        new_content = [{"type": "text", "text": body, "block": "unstyled", "runs": runs}]
        new_content.extend(images)
        conn.execute("UPDATE articles SET content_json = ? WHERE tweet_id = ?", (json.dumps(new_content), tweet_id))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})


@app.route("/delete-article/<year>/<tweet_id>", methods=["POST"])
def delete_article(year, tweet_id):
    if not os.path.exists(db_path(year)):
        return jsonify({"error": "not found"}), 404
    ensure_db(year)
    conn = get_db(year)
    c = conn.cursor()
    # Collect media refs for this article
    rows = c.execute(
        "SELECT file_path FROM media_refs WHERE tweet_id = ? AND owner_kind = 'article'",
        (tweet_id,),
    ).fetchall()
    files = [r[0] for r in rows if r[0]]
    c.execute("DELETE FROM media_refs WHERE tweet_id = ? AND owner_kind = 'article'", (tweet_id,))
    c.execute("DELETE FROM articles WHERE tweet_id = ?", (tweet_id,))
    conn.commit()
    # Delete unreferenced files
    delete_unreferenced_media(year, set(files), conn)
    conn.close()
    return jsonify({"status": "ok"})


@app.route("/edit/<year>/<tweet_id>", methods=["POST"])
def edit_post(year, tweet_id):
    if not os.path.exists(db_path(year)):
        return jsonify({"error": "not found"}), 404
    ensure_db(year)
    data = request.get_json(silent=True) or {}
    new_text = data.get("text", "")
    conn = get_db(year)
    conn.execute("UPDATE posts SET text = ? WHERE tweet_id = ?", (new_text, tweet_id))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})


@app.route("/vacuum/<year>", methods=["POST"])
def vacuum(year):
    if not os.path.exists(db_path(year)):
        return jsonify({"error": "not found"}), 404
    ensure_db(year)
    path = db_path(year)
    conn = sqlite3.connect(path, timeout=30)
    try:
        # Make free pages visible under WAL
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before = conn.execute("PRAGMA freelist_count").fetchone()[0]
        conn.execute("PRAGMA incremental_vacuum")
        after = conn.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        reclaimed_pages = max(0, before - after)
        reclaimed_bytes = reclaimed_pages * page_size
    except Exception as e:
        conn.close()
        return jsonify({"status": "error", "error": str(e)}), 500
    conn.close()
    return jsonify({
        "status": "ok",
        "reclaimed_pages": reclaimed_pages,
        "reclaimed_bytes": reclaimed_bytes,
        "freelist_before": before,
        "freelist_after": after,
    })


# ---------- 7. Embedded UI ----------



def check_ytdlp() -> None:
    try:
        r = subprocess.run([YTDLP, "--version"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            print(f"[ok] yt-dlp {r.stdout.strip()}")
        else:
            print("[warning] yt-dlp present but returned non-zero")
    except Exception:
        print(f"[warning] yt-dlp not found at {YTDLP}. Direct video URLs will still work; yt-dlp fallback will be skipped.")
    if os.path.isfile(COOKIES):
        print(f"[ok] cookies.txt found — yt-dlp will use it for sensitive/protected media")
    else:
        print("[info] no cookies.txt next to yt-dlp.exe (optional; helps sensitive media)")


if __name__ == "__main__":
    print("X Archiver Server running on http://127.0.0.1:5000")
    print("GUI: http://127.0.0.1:5000")
    print("No authentication required (localhost only).")
    check_ytdlp()
    app.run(host="127.0.0.1", port=5000, threaded=True)