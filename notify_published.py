import os
import re
import time
from datetime import datetime, timezone
import requests

BUFFER_API_KEY = os.environ.get("BUFFER_API_KEY", "").strip()
BUFFER_CHANNEL_IDS = os.environ.get("BUFFER_CHANNEL_IDS", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
WATCH_SECONDS = int(os.environ.get("WATCH_SECONDS", "2400"))  # Watch up to 40 min
NOTIFIED_FILE = "notified_posts.txt"

# Buffer daily slots in UTC (hours, minutes)
PUBLISH_SLOTS_UTC = [(15, 15), (18, 15), (21, 15), (23, 15)]


def load_notified() -> set[str]:
    if not os.path.exists(NOTIFIED_FILE):
        return set()
    with open(NOTIFIED_FILE, "r", encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}


def save_notified(post_id: str) -> None:
    with open(NOTIFIED_FILE, "a", encoding="utf-8") as f:
        f.write(f"{post_id}\n")


def send_telegram(text: str) -> None:
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "disable_web_page_preview": False,
        },
        timeout=15,
    )


def resolve_direct_tiktok_url(external_link: str) -> str:
    if "/video/" in external_link:
        return external_link
    match = re.search(r"tiktok\.com/@([A-Za-z0-9_.]+)", external_link)
    if not match:
        return external_link
    handle = match.group(1)
    try:
        resp = requests.get(
            f"https://www.tiktok.com/@{handle}",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            timeout=15,
        )
        vid_ids = re.findall(rf"/@{re.escape(handle)}/video/(\d+)", resp.text)
        if not vid_ids:
            vid_ids = re.findall(r'"id":"(\d{18,20})"', resp.text)
        if vid_ids:
            newest_id = max(vid_ids, key=int)
            return f"https://www.tiktok.com/@{handle}/video/{newest_id}"
    except Exception:
        pass
    return external_link


def check_buffer_once(notified: set[str]) -> bool:
    if not (BUFFER_API_KEY and BUFFER_CHANNEL_IDS):
        raise ValueError("Missing BUFFER_API_KEY or BUFFER_CHANNEL_IDS.")

    channel_ids = [c.strip() for c in BUFFER_CHANNEL_IDS.split(",") if c.strip()]
    headers = {
        "Authorization": f"Bearer {BUFFER_API_KEY}",
        "Content-Type": "application/json",
    }
    query = """
    query GetSentPosts($channelId: ChannelId!) {
      posts(input: { channelIds: [$channelId], status: sent, first: 5 }) {
        edges {
          node {
            id
            status
            externalLink
            text
            channel {
              service
            }
          }
        }
      }
    }
    """
    found_new = False
    for ch_id in channel_ids:
        resp = requests.post(
            "https://api.buffer.com",
            headers=headers,
            json={"query": query, "variables": {"channelId": ch_id}},
            timeout=20,
        )
        edges = (((resp.json().get("data") or {}).get("posts") or {}).get("edges")) or []
        for edge in edges:
            node = edge.get("node") or {}
            post_id = str(node.get("id", "")).strip()
            link = str(node.get("externalLink", "")).strip()
            service = str(((node.get("channel") or {}).get("service")) or "post").lower()
            if not post_id or post_id in notified or not link:
                continue

            if service == "tiktok":
                direct_link = resolve_direct_tiktok_url(link)
                if "/video/" not in direct_link:
                    # Wait 15s and retry once so TikTok finishes indexing the direct URL
                    time.sleep(15)
                    direct_link = resolve_direct_tiktok_url(link)
                link = direct_link

            caption_preview = (node.get("text") or "").split("\n")[0][:70]
            send_telegram(
                f"🚀 Live on {service.upper()}!\n\n"
                f"🔗 Direct Link:\n{link}\n\n"
                f"📝 {caption_preview}\n"
                f"⚡ Submit to Whop Content Rewards now (within 30-min window)."
            )
            save_notified(post_id)
            notified.add(post_id)
            found_new = True
            print(f"Notified {service} post {post_id}: {link}")
    return found_new


def seconds_until_next_slot() -> int:
    now = datetime.now(timezone.utc)
    now_mins = now.hour * 60 + now.minute
    for h, m in PUBLISH_SLOTS_UTC:
        slot_mins = h * 60 + m
        diff = slot_mins - now_mins
        if 0 < diff <= 35:
            return max(0, diff * 60 - now.second)
    return 0


def main() -> None:
    notified = load_notified()
    # Immediate check first (handles manual runs or already-published slots)
    if check_buffer_once(notified):
        return

    wait_sec = seconds_until_next_slot()
    if wait_sec > 0:
        print(f"Runner ready early. Waiting {wait_sec}s for exact Buffer publish slot...")
        time.sleep(wait_sec + 10)

    deadline = time.time() + min(WATCH_SECONDS, 2400)
    while time.time() < deadline:
        if check_buffer_once(notified):
            # Poll 45s more so both TikTok and YouTube links send in the same run
            time.sleep(45)
            check_buffer_once(notified)
            return
        time.sleep(20)

    print("Watch window ended with no new published posts.")


if __name__ == "__main__":
    main()
