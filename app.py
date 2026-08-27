import os
import re
import uuid
import json
from html import unescape
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from datetime import datetime, timezone
from functools import wraps

from bson import ObjectId
from dotenv import load_dotenv
from flask import (
    Flask, abort, flash, jsonify, redirect, render_template,
    request, session, url_for,
)
from pymongo import MongoClient

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY")

if not app.secret_key:
    raise RuntimeError("SECRET_KEY environment variable is not configured")

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=True,
)

MONGO_URI = os.getenv("MONGO_URI", "")
DB_NAME = os.getenv("DB_NAME", "tsukomi_studyhub")
REQUIRED_WATCH_SECONDS = int(os.getenv("REQUIRED_WATCH_SECONDS", "40"))
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()

client = MongoClient(MONGO_URI) if MONGO_URI else None
db = client[DB_NAME] if client else None


def now():
    return datetime.now(timezone.utc)


def require_db():
    if db is None:
        abort(503, description="MongoDB is not configured. Add MONGO_URI to .env.")


def record_analytics_event(event, video=None, watched_seconds=0):
    """Store one analytics event using the same field names used by the dashboard."""
    if db is None:
        return

    analytics_session_id = session.get("analytics_session_id")
    if not analytics_session_id:
        analytics_session_id = str(uuid.uuid4())
        session["analytics_session_id"] = analytics_session_id
        session.modified = True

    document = {
        "event": event,
        "analytics_session_id": analytics_session_id,
        "created_at": now(),
        "watched_seconds": float(watched_seconds or 0),
    }

    if video:
        document.update({
            "video_id": str(video["_id"]),
            "video_title": video.get("title", ""),
            "subject": video.get("subject", ""),
            "unit": video.get("unit", ""),
            "year": video.get("year", ""),
            "semester": video.get("semester", ""),
            "slug": video.get("slug", ""),
        })

    db.analytics_events.insert_one(document)


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("admin"):
            return redirect(url_for("admin_login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper


def slugify(value):
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9\s-]", "", value)
    value = re.sub(r"[\s-]+", "-", value).strip("-")
    return value


def extract_youtube_id(url):
    """Accept common YouTube URL formats and return the video ID."""
    if not url:
        return None

    try:
        parsed = urlparse(url.strip())
        host = parsed.netloc.lower().split(":")[0]
        path = parsed.path.strip("/")

        if host in {"youtu.be", "www.youtu.be"}:
            candidate = path.split("/")[0]
        elif host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
            if parsed.path == "/watch":
                candidate = parse_qs(parsed.query).get("v", [""])[0]
            elif path.startswith("embed/"):
                candidate = path.split("/", 1)[1].split("/")[0]
            elif path.startswith("shorts/"):
                candidate = path.split("/", 1)[1].split("/")[0]
            elif path.startswith("live/"):
                candidate = path.split("/", 1)[1].split("/")[0]
            else:
                candidate = ""
        else:
            candidate = ""

        if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate):
            return candidate
    except Exception:
        return None

    return None


def _http_json(url, timeout=10):
    request = Request(
        url,
        headers={
            "User-Agent": "TSUKOMI-StudyHub/1.0",
            "Accept": "application/json",
        },
    )
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _parse_iso8601_duration(value):
    if not value:
        return None
    match = re.fullmatch(
        r"P(?:(?P<days>\d+)D)?T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?",
        value,
    )
    if not match:
        return None
    return (
        int(match.group("days") or 0) * 86400
        + int(match.group("hours") or 0) * 3600
        + int(match.group("minutes") or 0) * 60
        + int(match.group("seconds") or 0)
    )


def _clean_text(value):
    return re.sub(r"\s+", " ", (value or "")).strip()


def _extract_section_lines(description, heading_patterns):
    """Extract bullet/list items from a labelled section in a YouTube description."""
    lines = [line.strip() for line in (description or "").splitlines()]
    found = []
    active = False

    for line in lines:
        if not line:
            if active and found:
                # Keep going through one blank line; YouTube descriptions often
                # contain spacing between a heading and its bullets.
                continue
            continue

        if any(re.search(pattern, line, re.I) for pattern in heading_patterns):
            active = True
            continue

        if not active:
            continue

        # A new common section heading means the current section is over.
        if re.match(
            r"^(?:🎯|📚|📘|🧮|🔥|📄|👍|💬|📤|🔔|#|subscribe|perfect for|important numericals|download|free pdf)",
            line,
            re.I,
        ):
            if found:
                break
            continue

        item = re.sub(r"^[•*\-–—\d.)]+\s*", "", line).strip()
        item = re.sub(r"^✅\s*", "", item).strip()
        if item:
            found.append(item)

    return found[:30]


def _extract_youtube_page_metadata(video_id, canonical_url):
    """Best-effort public-page fallback when YOUTUBE_API_KEY is unavailable.

    YouTube's oEmbed endpoint intentionally does not expose the description.
    The public watch page usually contains the description in the embedded
    player JSON, so we use it as a fallback. This is deliberately best-effort:
    the official Data API remains the preferred source.
    """
    result = {
        "description": "",
        "published_at": "",
        "page_metadata_available": False,
    }

    request = Request(
        canonical_url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/151.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        },
    )

    with urlopen(request, timeout=12) as response:
        html = response.read().decode("utf-8", errors="replace")

    # Preferred: player response contains the complete shortDescription.
    match = re.search(r'"shortDescription":"((?:\\.|[^"\\])*)"', html)
    if match:
        try:
            result["description"] = json.loads('"' + match.group(1) + '"')
        except Exception:
            result["description"] = unescape(match.group(1))

    if not result["description"]:
        # Fallback to the page's description meta tag.
        meta_match = re.search(
            r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\']([^"\']*)',
            html,
            re.I,
        )
        if meta_match:
            result["description"] = unescape(meta_match.group(1))

    date_match = re.search(r'"publishDate":"(\d{4}-\d{2}-\d{2})"', html)
    if date_match:
        result["published_at"] = date_match.group(1)
    else:
        date_match = re.search(r'itemprop=["\']datePublished["\'][^>]+content=["\']([^"\']+)', html, re.I)
        if date_match:
            result["published_at"] = date_match.group(1)

    result["page_metadata_available"] = bool(
        result["description"] or result["published_at"]
    )
    return result


def infer_youtube_metadata(title, description):
    """Infer StudyHub fields from the video's title and description."""
    text = f"{title}\n{description}"
    lower = text.lower()

    unit_match = re.search(r"\bunit\s*[-:]?\s*(\d+)\b", text, re.I)
    semester_match = re.search(
        r"\b(?:b\.?tech\s*)?(\d+)(?:st|nd|rd|th)?\s*(?:semester|sem)\b",
        text,
        re.I,
    )
    year_match = re.search(r"\b([1-4])(?:st|nd|rd|th)?\s*year\b", text, re.I)
    code_match = re.search(r"\b([A-Z]{2,8}[- ]\d{2,4})\b", text.upper())

    semester = semester_match.group(1) if semester_match else ""
    year = year_match.group(1) if year_match else ""

    # RGPV semester mapping: Sem 1-2 = Year 1, 3-4 = Year 2, etc.
    if not year and semester:
        try:
            year = str((int(semester) + 1) // 2)
        except ValueError:
            pass

    subject = ""
    subject_patterns = [
        (r"operating\s+systems?|\bos\b", "Operating Systems"),
        (r"computer\s+organization|computer\s+architecture|\bcoa\b", "Computer Organization & Architecture"),
        (r"analysis\s*(?:and|&)\s*design\s*of\s*algorithms?|\bada\b", "Analysis & Design of Algorithms"),
        (r"software\s+engineering|\bse\b", "Software Engineering"),
        (r"programming\s+practices?", "Programming Practices"),
        (r"mathematics\s*[- ]?(?:iii|3|3rd)", "Mathematics-III"),
    ]
    for pattern, name in subject_patterns:
        if re.search(pattern, lower, re.I):
            subject = name
            break

    if not subject:
        subject_match = re.search(r"\b(?:subject|course)\s*[:\-]\s*([^\n|]+)", text, re.I)
        if subject_match:
            subject = _clean_text(subject_match.group(1))

    lecture_type = ""
    if re.search(r"\bone\s*shot\b|complete\s*revision", lower):
        lecture_type = "One Shot / Complete Revision"
    elif "revision" in lower:
        lecture_type = "Revision"

    main_topic = ""
    title_parts = [part.strip() for part in title.split("|") if part.strip()]
    if len(title_parts) >= 2:
        main_topic = re.sub(
            r"\bone\s*shot\b|\bcomplete\s*revision\b",
            "",
            title_parts[1],
            flags=re.I,
        ).strip(" -🔥")

    topics = _extract_section_lines(
        description,
        [r"topics?\s*covered", r"unit\s*\d+\s*[—-]\s*topics?", r"topics?\s*covered:", r"topics?"],
    )

    numericals = []
    numerical_match = re.search(
        r"important\s*numericals?\s*:\s*(.+?)(?:\n|$)",
        description or "",
        re.I,
    )
    if numerical_match:
        numericals = [
            _clean_text(item)
            for item in re.split(r",|\band\b|;", numerical_match.group(1))
            if _clean_text(item)
        ]

    hashtags = sorted(set(re.findall(r"#[A-Za-z0-9_]+", description or "")))

    # PDF/notes links commonly appear on the line after the label, sometimes
    # with an emoji. Prefer Drive/Docs links and otherwise accept a direct PDF.
    all_urls = re.findall(r"https?://[^\s<>\"']+", description or "")
    cleaned_urls = [url.rstrip(".,)>]}") for url in all_urls]
    notes_url = ""

    for url in cleaned_urls:
        if re.search(r"drive\.google\.com|docs\.google\.com|\.pdf(?:\?|$)", url, re.I):
            notes_url = url
            break

    if not notes_url:
        for match in re.finditer(r"(?:pdf|notes?|download)[^\n]{0,250}(https?://\S+)", description or "", re.I):
            notes_url = match.group(1).rstrip(".,)>]}")
            break

    return {
        "year": year,
        "semester": semester,
        "subject": subject,
        "unit": unit_match.group(1) if unit_match else "",
        "subject_code": code_match.group(1).replace(" ", "-") if code_match else "",
        "main_topic": main_topic,
        "lecture_type": lecture_type,
        "topics": topics,
        "important_numericals": numericals,
        "hashtags": hashtags,
        "notes_url": notes_url,
    }


def fetch_youtube_metadata(youtube_url):
    video_id = extract_youtube_id(youtube_url)
    if not video_id:
        raise ValueError("That is not a valid YouTube video URL.")

    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    result = {
        "youtube_id": video_id,
        "youtube_url": canonical_url,
        "thumbnail_url": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "metadata_source": "youtube_oembed",
        "api_available": bool(YOUTUBE_API_KEY),
        "page_fallback_used": False,
    }

    # oEmbed provides title/channel/thumbnail without an API key.
    try:
        oembed = _http_json(
            "https://www.youtube.com/oembed?" + urlencode({"url": canonical_url, "format": "json"})
        )
        result.update({
            "title": oembed.get("title", ""),
            "channel_title": oembed.get("author_name", ""),
            "channel_url": oembed.get("author_url", ""),
            "thumbnail_url": oembed.get("thumbnail_url") or result["thumbnail_url"],
        })
    except Exception:
        result.update({"title": "", "channel_title": "", "channel_url": ""})

    if YOUTUBE_API_KEY:
        params = urlencode({
            "part": "snippet,contentDetails,statistics,status",
            "id": video_id,
            "key": YOUTUBE_API_KEY,
        })
        data = _http_json("https://www.googleapis.com/youtube/v3/videos?" + params)
        items = data.get("items", [])
        if not items:
            raise ValueError("YouTube could not find a public video for that URL.")

        item = items[0]
        snippet = item.get("snippet", {})
        details = item.get("contentDetails", {})
        stats = item.get("statistics", {})
        thumbs = snippet.get("thumbnails", {})
        best_thumb = thumbs.get("maxres") or thumbs.get("high") or thumbs.get("medium") or thumbs.get("default") or {}

        result.update({
            "metadata_source": "youtube_data_api",
            "title": snippet.get("title", result.get("title", "")),
            "description": snippet.get("description", ""),
            "channel_title": snippet.get("channelTitle", result.get("channel_title", "")),
            "channel_id": snippet.get("channelId", ""),
            "published_at": snippet.get("publishedAt", ""),
            "thumbnail_url": best_thumb.get("url", result["thumbnail_url"]),
            "tags": snippet.get("tags", []),
            "category_id": snippet.get("categoryId", ""),
            "duration_seconds": _parse_iso8601_duration(details.get("duration")),
            "duration_iso8601": details.get("duration", ""),
            "caption_available": details.get("caption") == "true",
            "embeddable": item.get("status", {}).get("embeddable", True),
            "view_count": int(stats.get("viewCount", 0) or 0),
            "like_count": int(stats.get("likeCount", 0) or 0),
            "comment_count": int(stats.get("commentCount", 0) or 0),
        })
    else:
        result.update({
            "description": "",
            "tags": [],
            "duration_seconds": None,
            "view_count": None,
            "like_count": None,
            "comment_count": None,
            "published_at": "",
            "channel_id": "",
        })

        # Try the public YouTube page so the importer can still detect the
        # description, RGPV fields and Google Drive PDF without an API key.
        try:
            page_meta = _extract_youtube_page_metadata(video_id, canonical_url)
            if page_meta.get("description"):
                result["description"] = page_meta["description"]
                result["metadata_source"] = "youtube_oembed+public_page"
                result["page_fallback_used"] = True
            if page_meta.get("published_at"):
                result["published_at"] = page_meta["published_at"]
        except Exception:
            # oEmbed is still useful even if YouTube blocks the public-page fallback.
            pass

    result.update(infer_youtube_metadata(result.get("title", ""), result.get("description", "")))
    result["slug"] = slugify(result.get("title", ""))
    return result


@app.route("/admin/youtube/inspect", methods=["POST"])
@admin_required
def admin_youtube_inspect():
    youtube_url = (request.get_json(silent=True) or {}).get("youtube_url", "").strip()
    if not youtube_url:
        return jsonify({"ok": False, "error": "Paste a YouTube video URL first."}), 400

    try:
        metadata = fetch_youtube_metadata(youtube_url)
    except HTTPError as exc:
        if exc.code == 403:
            return jsonify({
                "ok": False,
                "error": "YouTube API rejected the request. Check YOUTUBE_API_KEY and make sure YouTube Data API v3 is enabled.",
            }), 502
        return jsonify({"ok": False, "error": f"YouTube returned HTTP {exc.code}."}), 502
    except (URLError, TimeoutError):
        return jsonify({"ok": False, "error": "Could not reach YouTube right now. Check your internet connection."}), 502
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Could not fetch this video: {exc}"}), 502

    return jsonify({"ok": True, "metadata": metadata})


@app.route("/")
def home():
    require_db()
    videos = list(db.videos.find({"published": True}).sort("created_at", -1))
    return render_template("index.html", videos=videos)


@app.route("/watch/<slug>")
def watch(slug):
    require_db()
    video = db.videos.find_one({"slug": slug, "published": True})
    if not video:
        abort(404)

    return render_template(
        "watch.html",
        video=video,
        required_watch_seconds=REQUIRED_WATCH_SECONDS,
    )


@app.route("/api/watch/<video_id>/start", methods=["POST"])
def watch_start(video_id):
    require_db()

    try:
        video = db.videos.find_one({
            "_id": ObjectId(video_id),
            "published": True,
        })
    except Exception:
        abort(404)

    if not video:
        abort(404)

    session["watch_video_id"] = str(video["_id"])
    session["watch_started_at"] = now().isoformat()
    session["watch_seconds"] = 0
    session["analytics_last_progress"] = 0
    session["analytics_unlock_recorded"] = False
    session.modified = True

    record_analytics_event("video_start", video, 0)

    return jsonify({
        "ok": True,
        "required_seconds": REQUIRED_WATCH_SECONDS,
    })


@app.route("/api/watch/<video_id>/progress", methods=["POST"])
def watch_progress(video_id):
    require_db()

    if session.get("watch_video_id") != video_id:
        return jsonify({
            "ok": False,
            "error": "Watch session not started.",
        }), 400

    data = request.get_json(silent=True) or {}

    try:
        client_seconds = float(data.get("watched_seconds", 0))
    except (TypeError, ValueError):
        client_seconds = 0

    previous = float(session.get("watch_seconds", 0))

    if client_seconds < previous:
        client_seconds = previous

    # Prevent a large artificial jump from the browser.
    client_seconds = min(client_seconds, previous + 3)

    session["watch_seconds"] = client_seconds
    session.modified = True

    # Fetch the video only when we need to write an analytics event.
    last_recorded = float(session.get("analytics_last_progress", 0))

    # Store progress approximately every 5 seconds instead of every heartbeat.
    if client_seconds >= last_recorded + 5:
        try:
            video = db.videos.find_one({
                "_id": ObjectId(video_id),
                "published": True,
            })
        except Exception:
            video = None

        if video:
            record_analytics_event(
                "watch_progress",
                video,
                client_seconds,
            )
            session["analytics_last_progress"] = client_seconds
            session.modified = True

    unlocked = client_seconds >= REQUIRED_WATCH_SECONDS

    return jsonify({
        "ok": True,
        "watched_seconds": client_seconds,
        "required_seconds": REQUIRED_WATCH_SECONDS,
        "unlocked": unlocked,
    })


@app.route("/api/watch/<video_id>/unlock", methods=["POST"])
def unlock(video_id):
    require_db()

    if session.get("watch_video_id") != video_id:
        return jsonify({
            "ok": False,
            "error": "Invalid watch session.",
        }), 400

    watched = float(session.get("watch_seconds", 0))

    if watched < REQUIRED_WATCH_SECONDS:
        return jsonify({
            "ok": False,
            "unlocked": False,
            "watched_seconds": watched,
            "required_seconds": REQUIRED_WATCH_SECONDS,
        }), 403

    try:
        video = db.videos.find_one({
            "_id": ObjectId(video_id),
            "published": True,
        })
    except Exception:
        abort(404)

    if not video:
        abort(404)

    session["unlocked_video_id"] = video_id

    # Count one completion per watch session.
    if not session.get("analytics_unlock_recorded", False):
        record_analytics_event(
            "notes_unlock",
            video,
            watched,
        )
        session["analytics_unlock_recorded"] = True
        session.modified = True

    return jsonify({
        "ok": True,
        "unlocked": True,
        "notes_url_allowed": True,
    })


@app.route("/api/watch/<video_id>/download", methods=["GET"])
def download_redirect(video_id):
    require_db()

    # Student must have unlocked the notes first
    if session.get("unlocked_video_id") != video_id:
        return redirect(
            url_for(
                "watch",
                slug=_slug_for_video(video_id)
            )
        )

    try:
        video = db.videos.find_one({
            "_id": ObjectId(video_id),
            "published": True
        })
    except Exception:
        abort(404)

    if not video:
        abort(404)

    # Record the notes download BEFORE redirecting
    record_analytics_event(
        "notes_download",
        video,
        watched_seconds=session.get("watch_seconds", 0)
    )

    # Send student to the actual notes URL
    return redirect(video["notes_url"])
    require_db()

    if session.get("unlocked_video_id") != video_id:
        return redirect(url_for("watch", slug=_slug_for_video(video_id)))

    try:
        video = db.videos.find_one({
            "_id": ObjectId(video_id),
            "published": True,
        })
    except Exception:
        abort(404)

    if not video:
        abort(404)

    record_analytics_event(
        "notes_download",
        video,
        session.get("watch_seconds", 0),
    )

    return redirect(video["notes_url"])


def _slug_for_video(video_id):
    try:
        video = db.videos.find_one({"_id": ObjectId(video_id)})
        return video["slug"] if video else ""
    except Exception:
        return ""


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")

        admin_username = os.getenv("ADMIN_USERNAME")
        admin_password = os.getenv("ADMIN_PASSWORD")

        if (
            admin_username
            and admin_password
            and username == admin_username
            and password == admin_password
        ):
            session["admin"] = True
            return redirect(
                request.args.get("next") or url_for("admin_dashboard")
            )

        flash("Invalid credentials.", "error")

    return render_template("admin_login.html")


@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("home"))


@app.route("/admin")
@admin_required
def admin_dashboard():
    require_db()

    videos = list(db.videos.find().sort("created_at", -1))
    total_videos = db.videos.count_documents({})
    published = db.videos.count_documents({"published": True})
    drafts = db.videos.count_documents({
        "published": False,
        "status": "draft",
    })
    disabled = db.videos.count_documents({
        "published": False,
        "status": {"$ne": "draft"},
    })

    return render_template(
        "admin.html",
        videos=videos,
        total_videos=total_videos,
        published=published,
        drafts=drafts,
        disabled=disabled,
        required_watch_seconds=REQUIRED_WATCH_SECONDS,
    )


# ============================================================
# ADMIN CONTENT LIBRARY
# ============================================================

@app.route("/admin/content")
@admin_required
def admin_content():
    require_db()

    videos = list(db.videos.find().sort("created_at", -1))
    total_videos = db.videos.count_documents({})
    published = db.videos.count_documents({"published": True})
    drafts = db.videos.count_documents({
        "published": False,
        "status": "draft",
    })
    disabled = db.videos.count_documents({
        "published": False,
        "status": {"$ne": "draft"},
    })

    return render_template(
        "admin_content.html",
        videos=videos,
        total_videos=total_videos,
        published=published,
        drafts=drafts,
        disabled=disabled,
        required_watch_seconds=REQUIRED_WATCH_SECONDS,
    )


@app.route("/admin/videos/new", methods=["POST"])
@admin_required
def create_video():
    require_db()

    title = request.form.get("title", "").strip()
    year = request.form.get("year", "").strip()
    semester = request.form.get("semester", "").strip()
    slug = slugify(request.form.get("slug", "").strip() or title)
    subject = request.form.get("subject", "").strip()
    unit = request.form.get("unit", "").strip()
    description = request.form.get("description", "").strip()
    youtube_url = request.form.get("youtube_url", "").strip()
    notes_url = request.form.get("notes_url", "").strip()
    status = request.form.get("status", "published").strip().lower()
    metadata_json = request.form.get("youtube_metadata_json", "").strip()

    youtube_id = extract_youtube_id(youtube_url)

    metadata = {}
    if metadata_json:
        try:
            metadata = json.loads(metadata_json)
        except json.JSONDecodeError:
            metadata = {}

    if status not in {"published", "draft"}:
        status = "published"

    if not title or not slug or not youtube_id or (status == "published" and not notes_url):
        flash(
            "Title and valid YouTube URL are required. A notes URL is required when publishing.",
            "error",
        )
        return redirect(url_for("admin_dashboard"))

    if db.videos.find_one({"slug": slug}):
        flash("That slug already exists. Choose another.", "error")
        return redirect(url_for("admin_dashboard"))

    video = {
        "title": title,
        "slug": slug,
        "year": year,
        "semester": semester,
        "subject": subject,
        "unit": unit,
        "description": description,
        "youtube_url": youtube_url,
        "youtube_id": youtube_id,
        "notes_url": notes_url,
        "thumbnail_url": metadata.get("thumbnail_url", f"https://i.ytimg.com/vi/{youtube_id}/hqdefault.jpg"),
        "channel_title": metadata.get("channel_title", ""),
        "channel_id": metadata.get("channel_id", ""),
        "channel_url": metadata.get("channel_url", ""),
        "published_at": metadata.get("published_at", ""),
        "duration_seconds": metadata.get("duration_seconds"),
        "view_count": metadata.get("view_count"),
        "like_count": metadata.get("like_count"),
        "comment_count": metadata.get("comment_count"),
        "tags": metadata.get("tags", []),
        "hashtags": metadata.get("hashtags", []),
        "topics": metadata.get("topics", []),
        "important_numericals": metadata.get("important_numericals", []),
        "subject_code": metadata.get("subject_code", ""),
        "main_topic": metadata.get("main_topic", ""),
        "lecture_type": metadata.get("lecture_type", ""),
        "youtube_metadata_source": metadata.get("metadata_source", ""),
        "status": status,
        "published": status == "published",
        "created_at": now(),
        "updated_at": now(),
    }

    db.videos.insert_one(video)

    if status == "draft":
        flash("Video saved as draft.", "success")
    else:
        flash("Video published successfully.", "success")

    return redirect(url_for("admin_dashboard"))


@app.route("/admin/videos/<video_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_video(video_id):
    require_db()

    try:
        video = db.videos.find_one({"_id": ObjectId(video_id)})
    except Exception:
        abort(404)

    if not video:
        abort(404)

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        slug = slugify(request.form.get("slug", "").strip() or title)
        year = request.form.get("year", "").strip()
        semester = request.form.get("semester", "").strip()
        subject = request.form.get("subject", "").strip()
        unit = request.form.get("unit", "").strip()
        description = request.form.get("description", "").strip()
        youtube_url = request.form.get("youtube_url", "").strip()
        notes_url = request.form.get("notes_url", "").strip()
        status = request.form.get("status", "published").strip().lower()
        youtube_id = extract_youtube_id(youtube_url)

        if status not in {"published", "draft"}:
            status = "published"

        if not title or not slug or not youtube_id or not notes_url:
            flash("Please fill all required fields correctly.", "error")
            return redirect(url_for("edit_video", video_id=video_id))

        duplicate = db.videos.find_one({
            "slug": slug,
            "_id": {"$ne": video["_id"]},
        })

        if duplicate:
            flash(
                "That slug is already being used by another video.",
                "error",
            )
            return redirect(url_for("edit_video", video_id=video_id))

        db.videos.update_one(
            {"_id": video["_id"]},
            {"$set": {
                "title": title,
                "slug": slug,
                "year": year,
                "semester": semester,
                "subject": subject,
                "unit": unit,
                "description": description,
                "youtube_url": youtube_url,
                "youtube_id": youtube_id,
                "notes_url": notes_url,
                "status": status,
                "published": status == "published",
                "updated_at": now(),
            }},
        )

        flash("Video updated successfully.", "success")
        return redirect(url_for("admin_dashboard"))

    return render_template("edit_video.html", video=video)


@app.route("/admin/videos/<video_id>/delete", methods=["POST"])
@admin_required
def delete_video(video_id):
    require_db()

    try:
        video = db.videos.find_one({"_id": ObjectId(video_id)})
    except Exception:
        abort(404)

    if not video:
        abort(404)

    db.videos.delete_one({"_id": video["_id"]})
    flash(f'Video "{video["title"]}" deleted.', "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/videos/<video_id>/toggle", methods=["POST"])
@admin_required
def toggle_video(video_id):
    require_db()

    try:
        video = db.videos.find_one({"_id": ObjectId(video_id)})
    except Exception:
        abort(404)

    if not video:
        abort(404)

    db.videos.update_one(
        {"_id": video["_id"]},
        {"$set": {
            "published": not video.get("published", True),
            "updated_at": now(),
        }},
    )

    return redirect(url_for("admin_dashboard"))


# ============================================================
# ADMIN ANALYTICS
# ============================================================

@app.route("/admin/analytics")
@admin_required
def admin_analytics():
    require_db()

    events = db.analytics_events

    total_views = events.count_documents({"event": "video_start"})
    notes_downloads = events.count_documents({"event": "notes_download"})
    completions = events.count_documents({"event": "notes_unlock"})

    unique_learners = len(
        events.distinct("analytics_session_id")
    )

    completion_rate = (
        round((completions / total_views) * 100, 1)
        if total_views > 0 else 0
    )

    # One maximum progress value per learner/video, then sum those values.
    watch_pipeline = [
        {"$match": {"event": "watch_progress"}},
        {"$group": {
            "_id": {
                "session": "$analytics_session_id",
                "video": "$video_id",
            },
            "max_watched": {"$max": "$watched_seconds"},
        }},
        {"$group": {
            "_id": None,
            "total_seconds": {"$sum": "$max_watched"},
        }},
    ]

    watch_result = list(events.aggregate(watch_pipeline))
    total_watch_seconds = (
        watch_result[0].get("total_seconds", 0)
        if watch_result else 0
    )
    total_watch_minutes = round(total_watch_seconds / 60, 1)

    subject_pipeline = [
        {"$match": {
            "event": "video_start",
            "subject": {"$nin": [None, ""]},
        }},
        {"$group": {
            "_id": "$subject",
            "views": {"$sum": 1},
        }},
        {"$sort": {"views": -1}},
        {"$limit": 10},
    ]

    subject_stats = list(events.aggregate(subject_pipeline))

    lecture_pipeline = [
        {"$match": {"event": "video_start"}},
        {"$group": {
            "_id": {
                "video_id": "$video_id",
                "title": "$video_title",
            },
            "views": {"$sum": 1},
        }},
        {"$sort": {"views": -1}},
        {"$limit": 10},
    ]

    lecture_stats = list(events.aggregate(lecture_pipeline))

    return render_template(
        "admin_analytics.html",
        total_views=total_views,
        unique_learners=unique_learners,
        total_watch_minutes=total_watch_minutes,
        notes_downloads=notes_downloads,
        completion_rate=completion_rate,
        subject_stats=subject_stats,
        lecture_stats=lecture_stats,
    )


@app.errorhandler(503)
def service_unavailable(error):
    return render_template(
        "error.html",
        code=503,
        message=error.description,
    ), 503


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=os.getenv("FLASK_DEBUG", "0") == "1",
    )