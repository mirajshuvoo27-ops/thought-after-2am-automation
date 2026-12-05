"""Upload Shorts privately and schedule their public release on YouTube."""
import json
import os
import random
import time
from datetime import datetime, time as daytime, timedelta, timezone
from zoneinfo import ZoneInfo

import httplib2

RETRIABLE_STATUS = {500, 502, 503, 504}
MAX_RETRIES = 6
CHUNK_SIZE = 4 * 1024 * 1024
EASTERN = ZoneInfo("America/New_York")
PUBLISH_HOURS = {"morning": 12, "evening": 18}


def log(msg):
    print(f"[upload] {msg}", flush=True)


def next_publish_at(slot, now=None):
    """Return the next noon/6pm New York release as a UTC RFC3339 timestamp."""
    if slot not in PUBLISH_HOURS:
        raise ValueError("slot must be 'morning' or 'evening'")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local_now = now.astimezone(EASTERN)
    target = datetime.combine(local_now.date(), daytime(PUBLISH_HOURS[slot]), tzinfo=EASTERN)
    if target <= local_now + timedelta(minutes=15):
        target += timedelta(days=1)
    return target.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _credentials():
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    missing = [k for k in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN") if not os.environ.get(k, "").strip()]
    if missing:
        raise RuntimeError("Missing GitHub Secret(s): " + ", ".join(missing))
    creds = Credentials(
        token=None,
        refresh_token=os.environ["YOUTUBE_REFRESH_TOKEN"].strip(),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YOUTUBE_CLIENT_ID"].strip(),
        client_secret=os.environ["YOUTUBE_CLIENT_SECRET"].strip(),
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    try:
        creds.refresh(Request())
    except RefreshError as e:
        raise RuntimeError(
            "Google refused the YouTube refresh token. If the OAuth consent screen is in Testing status, "
            "refresh tokens can expire after 7 days; publish the app or create a new token. "
            f"Details: {e}") from e
    log("OAuth token refreshed")
    return creds


def build_body(data, publish_at):
    """Build a private video resource with a scheduled public release."""
    if not publish_at:
        raise ValueError("publish_at is required; refusing immediate publication")
    return {
        "snippet": {
            "title": str(data["title"])[:100],
            "description": data.get("description", ""),
            "tags": data.get("tags", []),
            "categoryId": "27",
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_at,
            "selfDeclaredMadeForKids": False,
        },
    }


def upload_scheduled(path, data, publish_at):
    """Upload privately and schedule YouTube to make the video public."""
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    creds = _credentials()
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    body = build_body(data, publish_at)
    size_mb = os.path.getsize(path) / 1e6
    log(f"uploading {path} ({size_mb:.1f} MB) as PRIVATE; public release at {publish_at}")
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=CHUNK_SIZE, resumable=True)
    request = yt.videos().insert(part="snippet,status", body=body, media_body=media)

    response, retries, last_pct = None, 0, -1
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                pct = int(status.progress() * 100)
                if pct != last_pct:
                    log(f"upload progress {pct}%")
                    last_pct = pct
        except HttpError as e:
            code = getattr(e.resp, "status", None)
            if code in RETRIABLE_STATUS and retries < MAX_RETRIES:
                retries += 1
                _backoff(retries, f"HTTP {code}")
                continue
            raise RuntimeError(_explain_http_error(e)) from e
        except (httplib2.HttpLib2Error, ConnectionError, TimeoutError, OSError) as e:
            if retries < MAX_RETRIES:
                retries += 1
                _backoff(retries, f"{type(e).__name__}: {e}")
                continue
            raise RuntimeError(f"Network error during upload after {MAX_RETRIES} retries: {e}") from e

    video_id = response.get("id")
    if not video_id:
        raise RuntimeError(f"YouTube returned no video id: {json.dumps(response)[:300]}")
    _verify_scheduled(response, publish_at)
    return video_id


def _verify_scheduled(response, publish_at):
    status = response.get("status", {}) or {}
    privacy = status.get("privacyStatus")
    accepted_time = status.get("publishAt")
    log(f"YouTube reports privacyStatus={privacy}, publishAt={accepted_time}")
    if privacy != "private" or not accepted_time:
        raise RuntimeError("YouTube did not confirm a private scheduled upload. Check YouTube Studio.")
    requested = datetime.fromisoformat(publish_at.replace("Z", "+00:00"))
    accepted = datetime.fromisoformat(accepted_time.replace("Z", "+00:00"))
    if abs((accepted - requested).total_seconds()) > 60:
        raise RuntimeError("YouTube accepted a different publication time; verify it in YouTube Studio.")
    log("scheduled publication confirmed")


def _backoff(attempt, reason):
    delay = min(60, 2 ** attempt) + random.random()
    log(f"retryable error ({reason}); retry {attempt}/{MAX_RETRIES} in {delay:.0f}s")
    time.sleep(delay)


def _explain_http_error(e):
    text = ""
    try:
        text = e.content.decode("utf-8", "replace") if getattr(e, "content", None) else ""
    except Exception:
        pass
    code = getattr(e.resp, "status", "?")
    hint = ""
    if "quotaExceeded" in text or "uploadLimitExceeded" in text:
        hint = " The daily YouTube API quota or upload limit is used up."
    elif code == 401:
        hint = " The OAuth token was rejected; check the three YOUTUBE_* secrets."
    elif code == 403:
        hint = " The account may lack permission, the YouTube Data API may be disabled, or quota is exhausted."
    elif "invalidPublishAt" in text:
        hint = " YouTube requires publishAt to be in the future and privacyStatus to be private."
    return f"YouTube API error HTTP {code}.{hint} Response: {text[:500]}"
