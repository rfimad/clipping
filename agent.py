import os
import re
import json
import time
import asyncio
import subprocess
import requests
import gdown
import edge_tts
from google import genai

# Runtime Inputs & Secrets (supports both manual workflow_dispatch and automatic schedule)
VIDEO_URL = (
    os.environ.get("VIDEO_URL", "").strip()
    or os.environ.get("DEFAULT_VIDEO_URL", "").strip()
)
CAMPAIGN_NOTES = (
    os.environ.get("CAMPAIGN_NOTES", "").strip()
    or os.environ.get("DEFAULT_CAMPAIGN_NOTES", "").strip()
)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

# Built-in GitHub Actions environment variables
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "").strip()

# Buffer & Telegram Credentials
BUFFER_API_KEY = os.environ.get("BUFFER_API_KEY", "").strip()
BUFFER_CHANNEL_IDS = os.environ.get("BUFFER_CHANNEL_IDS", "").strip()
BUFFER_WEBHOOK_URL = os.environ.get("BUFFER_WEBHOOK_URL", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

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


def send_telegram_alert(message: str) -> None:
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
    except Exception as e:
        print(f"Telegram alert warning: {e}")


def download_from_google_drive(drive_url: str, used_items: set) -> tuple[str, str]:
    if not drive_url:
        raise ValueError(
            "VIDEO_URL and DEFAULT_VIDEO_URL are both empty. Add DEFAULT_VIDEO_URL in GitHub Secrets."
        )

    os.makedirs(DRIVE_DIR, exist_ok=True)
    drive_id = extract_drive_id(drive_url)

    if "/folders/" in drive_url:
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
                "All unused videos in your Google Drive queue folder are either processed or rate-limited. "
                "Copy new videos into your Drive queue folder."
            )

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
        raise RuntimeError("No downloadable video files were retrieved from that Google Drive URL.")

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

    client = genai.Client(api_key=GEMINI_API_KEY, http_options={"timeout": 90_000})

    analyze_window = min(duration_sec, 720)
    sample_audio = "drive_audio.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-t",
            str(analyze_window),
            "-i",
            video_path,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "24k",
            sample_audio,
        ],
        check=True,
    )

    uploaded = client.files.upload(file=sample_audio)
    upload_deadline = time.time() + 90
    while uploaded.state.name == "PROCESSING":
        if time.time() > upload_deadline:
            raise TimeoutError("Timed out waiting for Gemini File API processing.")
        time.sleep(2)
        uploaded = client.files.get(name=uploaded.name)

    min_sec = min(25, analyze_window)
    clip_len = min(32, max(min_sec, 28), analyze_window)
    max_start = max(0, analyze_window - clip_len)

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

Listen to this audio track (total duration {analyze_window}s):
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
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.5-flash",
    ]
    backoff_seconds = [4, 8, 12, 15]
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
    data["duration_sec"] = max(min_sec, min(analyze_window, int(data.get("duration_sec", clip_len))))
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
    safe_hook = re.sub(r"[:'\"\\]", "", top_hook).strip().upper() or "FINANCE & TRADING SECRETS"
    safe_tag = re.sub(r"[:'\"\\]", "", overlay_tag).strip() or "@capitaldecoded13"

    filter_complex = (
        "[0:v]scale=270:480:force_original_aspect_ratio=increase,"
        "crop=270:480,boxblur=6:2,scale=1080:1920,eq=brightness=-0.18[bg];"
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
        "ultrafast",
        "-crf",
        "23",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        final_mp4,
    ]
    subprocess.run(ff_cmd, check=True)


def host_temp_public_video(video_path: str) -> str:
    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
        raise RuntimeError("GITHUB_TOKEN or GITHUB_REPOSITORY missing from GitHub Actions environment.")

    api_base = f"https://api.github.com/repos/{GITHUB_REPOSITORY}"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }
    tag_name = "buffer-staging"

    rel_resp = requests.get(f"{api_base}/releases/tags/{tag_name}", headers=headers, timeout=30)
    if rel_resp.status_code == 200:
        release = rel_resp.json()
    else:
        create_resp = requests.post(
            f"{api_base}/releases",
            headers=headers,
            json={
                "tag_name": tag_name,
                "name": "Buffer Video Staging (Auto-Cleaned)",
                "body": "Ephemeral direct MP4 staging asset for Buffer ingestion.",
                "draft": False,
                "prerelease": True,
            },
            timeout=30,
        )
        create_resp.raise_for_status()
        release = create_resp.json()

    existing_assets = sorted(
        release.get("assets", []),
        key=lambda a: a.get("created_at", ""),
        reverse=True,
    )
    for asset in existing_assets[10:]:
        asset_id = asset.get("id")
        if asset_id:
            requests.delete(f"{api_base}/releases/assets/{asset_id}", headers=headers, timeout=20)

    asset_name = f"clip_{int(time.time())}.mp4"
    upload_url = f"https://uploads.github.com/repos/{GITHUB_REPOSITORY}/releases/{release['id']}/assets?name={asset_name}"
    with open(video_path, "rb") as f:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"Bearer {GITHUB_TOKEN}",
                "Content-Type": "video/mp4",
            },
            data=f.read(),
            timeout=120,
        )
    up_resp.raise_for_status()
    download_url = up_resp.json().get("browser_download_url", "")
    if not download_url:
        raise RuntimeError(f"GitHub Release upload did not return browser_download_url: {up_resp.text}")

    time.sleep(2)
    print(f"Hosted direct MP4 via GitHub Release CDN: {download_url}")
    return download_url


def get_buffer_channel_services(headers: dict) -> dict:
    query = """
    query GetChannelServices {
      account {
        organizations {
          channels {
            id
            service
          }
        }
      }
    }
    """
    try:
        resp = requests.post(
            "https://api.buffer.com",
            headers=headers,
            json={"query": query},
            timeout=20,
        )
        orgs = resp.json().get("data", {}).get("account", {}).get("organizations", [])
        mapping = {}
        for org in orgs:
            for ch in org.get("channels", []):
                mapping[ch["id"]] = str(ch.get("service", "")).lower()
        return mapping
    except Exception:
        return {}


def publish_to_buffer(public_video_url: str, title: str, caption: str, niche: str) -> str:
    if BUFFER_WEBHOOK_URL:
        resp = requests.post(
            BUFFER_WEBHOOK_URL,
            json={
                "video_url": public_video_url,
                "title": title,
                "caption": caption,
                "niche": niche,
            },
            timeout=30,
        )
        if resp.ok:
            return f"Sent to Buffer via Webhook (HTTP {resp.status_code})"
        raise RuntimeError(f"Buffer Webhook failed ({resp.status_code}): {resp.text}")

    if BUFFER_API_KEY and BUFFER_CHANNEL_IDS:
        channel_ids = [c.strip() for c in BUFFER_CHANNEL_IDS.split(",") if c.strip()]
        headers = {
            "Authorization": f"Bearer {BUFFER_API_KEY}",
            "Content-Type": "application/json",
        }
        channel_services = get_buffer_channel_services(headers)

        mutation = """
        mutation CreateVideoPost($input: CreatePostInput!) {
          createPost(input: $input) {
            ... on PostActionSuccess {
              post {
                id
              }
            }
            ... on MutationError {
              message
            }
          }
        }
        """
        results = []
        clean_title = (title or caption.split("\n")[0])[:95].strip() or "Finance & Trading Insights #Shorts"

        for ch_id in channel_ids:
            service = channel_services.get(ch_id, "")
            post_input = {
                "text": caption,
                "channelId": ch_id,
                "schedulingType": "automatic",
                "mode": "addToQueue",
                "assets": [
                    {
                        "video": {
                            "url": public_video_url,
                            "metadata": {"thumbnailOffset": 2000},
                        }
                    }
                ],
            }

            if service == "youtube":
                post_input["metadata"] = {
                    "youtube": {
                        "title": clean_title,
                        "categoryId": "27",
                    }
                }

            resp = requests.post(
                "https://api.buffer.com",
                headers=headers,
                json={"query": mutation, "variables": {"input": post_input}},
                timeout=30,
            )
            data = resp.json()
            create_res = data.get("data", {}).get("createPost", {})

            if (
                "post" not in create_res
                and "YouTube posts require a title" in str(create_res)
                and "metadata" not in post_input
            ):
                post_input["metadata"] = {
                    "youtube": {
                        "title": clean_title,
                        "categoryId": "27",
                    }
                }
                resp = requests.post(
                    "https://api.buffer.com",
                    headers=headers,
                    json={"query": mutation, "variables": {"input": post_input}},
                    timeout=30,
                )
                data = resp.json()
                create_res = data.get("data", {}).get("createPost", {})

            if "post" in create_res:
                results.append(f"{ch_id} ({service or 'channel'}): Queued (Post ID {create_res['post']['id']})")
            else:
                raise RuntimeError(f"Buffer GraphQL error on {ch_id}: {data}")
        return " | ".join(results)

    raise ValueError(
        "Missing Buffer credentials! Add either BUFFER_WEBHOOK_URL or (BUFFER_API_KEY + BUFFER_CHANNEL_IDS) in GitHub Secrets."
    )


def main() -> None:
    used_items = load_used_items()
    source_path, tracking_key = download_from_google_drive(VIDEO_URL, used_items)
    total_duration = get_video_duration(source_path)
    print(f"Downloaded from Google Drive: {tracking_key} ({total_duration}s)")

    plan = analyze_video_with_gemini(source_path, total_duration, CAMPAIGN_NOTES)
    niche = plan.get("detected_niche", "Finance & Wealth")
    title = plan.get("title", "Finance & Trading Breakdown #Shorts")
    print(f"Detected Niche: {niche} | Clip: {plan['start_sec']}s for {plan['duration_sec']}s")

    vo_file = "voiceover.mp3"
    final_file = "final_short.mp4"
    asyncio.run(generate_voiceover(plan["voiceover_script"], vo_file))
    render_vertical_clip(
        source_path,
        plan["start_sec"],
        plan["duration_sec"],
        plan.get("top_hook", "FINANCE & TRADING SECRETS"),
        plan.get("overlay_tag", "@capitaldecoded13"),
        vo_file,
        final_file,
    )

    public_clip_url = host_temp_public_video(final_file)
    buffer_status = publish_to_buffer(public_clip_url, title, plan["caption"], niche)

    save_used_item(tracking_key)

    send_telegram_alert(
        f"🎬 Clip Queued in Buffer!\n\n"
        f"📂 Source: {tracking_key}\n"
        f"📊 Niche: {niche}\n"
        f"📝 Title: {title}\n"
        f"⏳ You will receive the live TikTok link here once Buffer publishes it."
    )

    print(
        f"\n=== RUN COMPLETE ===\n"
        f"Detected Niche: {niche}\n"
        f"Drive Item: {tracking_key}\n"
        f"Title: {title}\n"
        f"Temp Video URL: {public_clip_url}\n"
        f"Buffer Status: {buffer_status}\n"
        f"Caption: {plan['caption']}\n"
    )


if __name__ == "__main__":
    main()
