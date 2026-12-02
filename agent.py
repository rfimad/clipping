import os
import re
import glob
import json
import time
import asyncio
import subprocess
import requests
import gdown
import edge_tts
from google import genai

# Runtime Inputs & Secrets
VIDEO_URL = os.environ.get("VIDEO_URL", "").strip()
CAMPAIGN_NOTES = os.environ.get("CAMPAIGN_NOTES", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

# Built-in GitHub Actions environment variables
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "").strip()

# Buffer Credentials
BUFFER_API_KEY = os.environ.get("BUFFER_API_KEY", "").strip()
BUFFER_CHANNEL_IDS = os.environ.get("BUFFER_CHANNEL_IDS", "").strip()
BUFFER_WEBHOOK_URL = os.environ.get("BUFFER_WEBHOOK_URL", "").strip()

USED_VIDEOS_FILE = "used_videos.txt"
VOICE_NAME = "en-US-BrianNeural"
DRIVE_DIR = "drive_footage"
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".m4v")


def load_used_items() -> set:
    if not os.path.exists(USED_VIDEOS_FILE):
        return set()
    with open(USED_VIDEOS_FILE, "r", encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}


def save_used_item(item_key: str) -> None:
    with open(USED_VIDEOS_FILE, "a", encoding="utf-8") as f:
        f.write(f"{item_key}\n")


def extract_drive_id(url: str) -> str:
    match = re.search(r"(?:/d/|id=|/folders/)([a-zA-Z0-9_-]{15,})", url)
    return match.group(1) if match else ""


def download_from_google_drive(drive_url: str, used_items: set) -> tuple[str, str]:
    if not drive_url:
        raise ValueError("VIDEO_URL is empty. Paste any Google Drive file or folder link.")

    os.makedirs(DRIVE_DIR, exist_ok=True)
    drive_id = extract_drive_id(drive_url)

    if "/folders/" in drive_url:
        # Use gdown's built-in skip_download=True to list all files in subfolders without downloading
        folder_entries = []
        try:
            folder_entries = gdown.download_folder(
                url=drive_url,
                output=DRIVE_DIR,
                quiet=True,
                use_cookies=False,
                skip_download=True,
            ) or []
        except Exception as e:
            print(f"Note: Folder metadata scan warning ({e})")

        if folder_entries:
            print(f"Discovered {len(folder_entries)} total items in Drive folder tree.")
            for item in folder_entries:
                file_id = getattr(item, "id", None)
                rel_path = getattr(item, "path", "") or ""
                fname = os.path.basename(rel_path)
                if not file_id or not fname.lower().endswith(VIDEO_EXTS):
                    continue

                tracking_key = f"{drive_id}:{fname}" if drive_id else fname
                if tracking_key not in used_items and fname not in used_items:
                    out_path = os.path.join(DRIVE_DIR, fname)
                    file_url = f"https://drive.google.com/uc?id={file_id}"
                    print(f"Downloading single unused video: {rel_path}")
                    try:
                        gdown.download(url=file_url, output=out_path, quiet=False)
                        if os.path.exists(out_path) and os.path.getsize(out_path) > 10_000:
                            return out_path, tracking_key
                    except Exception as e:
                        print(f"Skipping {fname} (Google Drive rate limit or access block: {e})")
                    if os.path.exists(out_path):
                        os.remove(out_path)

            raise RuntimeError(
                "All unused videos in that Google Drive folder are currently rate-limited by Google Drive (24h quota). "
                "Try again later or pass a single file URL."
            )

        # Fallback only if skip_download=True returned nothing
        try:
            gdown.download_folder(
                url=drive_url,
                output=DRIVE_DIR,
                quiet=False,
                use_cookies=False,
            )
        except Exception as e:
            print(f"Note: Folder download stopped partway ({e}), checking already-downloaded files...")
    else:
        unique_name = f"drive_{drive_id}.mp4" if drive_id else f"drive_{int(time.time())}.mp4"
        out_path = os.path.join(DRIVE_DIR, unique_name)
        direct_url = f"https://drive.google.com/uc?id={drive_id}" if drive_id else drive_url
        gdown.download(url=direct_url, output=out_path, quiet=False)

    files = []
    for root, _, filenames in os.walk(DRIVE_DIR):
        for fn in filenames:
            if fn.lower().endswith(VIDEO_EXTS):
                files.append(os.path.join(root, fn))
    files = sorted(set(files))

    if not files:
        raise RuntimeError(
            "No downloadable video files were retrieved from that Google Drive URL."
        )

    for path in files:
        fname = os.path.basename(path)
        tracking_key = f"{drive_id}:{fname}" if ("/folders/" in drive_url and drive_id) else fname
        if tracking_key not in used_items and fname not in used_items:
            return path, tracking_key

    print("All available videos in folder were previously used; cycling back to first available video.")
    return files[0], os.path.basename(files[0])


def get_video_duration(video_path: str) -> int:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return max(10, int(float(res.stdout.strip())))


def analyze_video_with_gemini(video_path: str, duration_sec: int, sponsor_notes: str) -> dict:
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY secret is missing in GitHub Repository Secrets.")

    client = genai.Client(api_key=GEMINI_API_KEY)

    sample_audio = "drive_audio.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-i", video_path, "-vn", "-ac", "1", "-b:a", "48k", sample_audio],
        check=True,
    )

    uploaded = client.files.upload(file=sample_audio)
    while uploaded.state.name == "PROCESSING":
        time.sleep(2)
        uploaded = client.files.get(name=uploaded.name)

    # Strictly enforce 25-32 seconds so clips never fall under 20s campaign rules
    min_sec = min(25, duration_sec)
    clip_len = min(32, max(min_sec, 28), duration_sec)
    max_start = max(0, duration_sec - clip_len)

    if sponsor_notes:
        monetization_instructions = (
            f"SPONSORED CAMPAIGN MODE: Follow these exact sponsor rules/codes: {sponsor_notes}. "
            "Include '#ad' in overlay_tag, title, and caption, and naturally deliver the sponsor offer in the voiceover."
        )
    else:
        monetization_instructions = (
            "ORGANIC MONETIZATION MODE (No active sponsor): Do NOT mention any promo codes or '#ad'. "
            "Focus 100% on high-retention viral storytelling, curiosity hooks, and actionable financial wisdom "
            "to maximize watch time, saves, and follower growth. Set overlay_tag to '@capitaldecoded13'."
        )

    prompt = f"""
You are an elite viral short-form editor and scriptwriter for @capitaldecoded13 covering ALL finance niches:
- Trading (Forex, Gold/XAUUSD, Futures, Options, Prop Firms, Technical Analysis)
- Investing & Wealth (Stocks, Dividends, Real Estate, Macro Economics, Psychology of Money)
- Business & Cashflow (Entrepreneurship, AI Automation, Side Hustles, High-Income Skills)

Listen to this audio track (total duration {duration_sec}s):
1. Automatically detect the exact finance sub-niche discussed in the audio.
2. Pick ONE highest-retention segment between {min_sec} and {clip_len} seconds (start_sec between 0 and {max_start}).
3. Apply these monetization rules:
{monetization_instructions}

Return ONLY valid JSON with these exact keys:
{{
  "detected_niche": "<2-4 word finance sub-niche, e.g. Gold & Forex Trading, Dividend Investing, Wealth Mindset>",
  "start_sec": <integer start timestamp in seconds between 0 and {max_start}>,
  "duration_sec": <integer between {min_sec} and {clip_len}>,
  "top_hook": "<short, bold 4-6 word uppercase screen hook under 32 chars, e.g. WHY 90% OF TRADERS FAIL>",
  "overlay_tag": "<short disclosure badge under 28 chars, e.g. @capitaldecoded13 or #ad | Code XYZ>",
  "title": "<punchy YouTube Shorts title under 75 chars with #Shorts>",
  "voiceover_script": "<punchy 65-80 word US English narration with a strong 3-second hook summarizing the sharpest financial insight>",
  "caption": "<viral caption for Shorts/TikTok/Reels with a thought-provoking CTA question and 5-7 targeted niche hashtags>"
}}
"""
    candidate_models = [
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
    ]
    backoff_seconds = [10, 20, 30, 45, 60, 60]
    response = None
    last_err = None

    for attempt, wait_sec in enumerate(backoff_seconds, start=1):
        model_name = candidate_models[(attempt - 1) % len(candidate_models)]
        try:
            print(f"Analyzing audio with {model_name} (attempt {attempt}/{len(backoff_seconds)})...")
            response = client.models.generate_content(
                model=model_name,
                contents=[uploaded, prompt],
                config={"response_mime_type": "application/json"},
            )
            break
        except Exception as e:
            last_err = e
            print(f"Model {model_name} busy/unavailable ({e}). Waiting {wait_sec}s before retry...")
            time.sleep(wait_sec)

    if response is None:
        raise RuntimeError(f"All Gemini attempts failed after retries: {last_err}")

    data = json.loads(response.text)
    data["start_sec"] = max(0, min(max_start, int(data.get("start_sec", 0))))
    data["duration_sec"] = max(min_sec, min(duration_sec, int(data.get("duration_sec", clip_len))))
    return data


async def generate_voiceover(text: str, out_mp3: str) -> None:
    communicate = edge_tts.Communicate(text, VOICE_NAME, rate="+4%")
    await communicate.save(out_mp3)


def render_vertical_clip(
    source_path: str,
    start_sec: int,
    duration_sec: int,
    top_hook: str,
    overlay_tag: str,
    vo_mp3: str,
    final_mp4: str,
) -> None:
    """
    Renders a TikTok/Shorts/Reels-compliant 1080x1920 vertical MP4:
    - 8-bit yuv420p H.264 High@L4.1 at constant 30fps (prevents 10-bit 4K source rejections on TikTok)
    - 44.1 kHz stereo AAC audio
    - Blurred zoomed background + uncropped 1080px foreground + safe-zone hook & disclosure badge
    """
    safe_hook = re.sub(r"[:'\"\\]", "", top_hook).strip().upper() or "FINANCE & TRADING SECRETS"
    safe_tag = re.sub(r"[:'\"\\]", "", overlay_tag).strip() or "@capitaldecoded13"

    filter_complex = (
        "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,boxblur=25:5,eq=brightness=-0.18[bg];"
        "[0:v]scale=1080:-2[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2,"
        f"drawtext=text='{safe_hook}':fontcolor=white:fontsize=50:"
        "box=1:boxcolor=black@0.80:boxborderw=18:x=(w-text_w)/2:y=360,"
        f"drawtext=text='{safe_tag}':fontcolor=white:fontsize=32:"
        "box=1:boxcolor=black@0.65:boxborderw=12:x=(w-text_w)/2:y=1330[v];"
        "[1:a]apad[a]"
    )

    ff_cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        str(start_sec),
        "-t",
        str(duration_sec),
        "-i",
        source_path,
        "-i",
        vo_mp3,
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-t",
        str(duration_sec),
        "-r",
        "30",
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-level",
        "4.1",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "veryfast",
        "-crf",
        "22",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
