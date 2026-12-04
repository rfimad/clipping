import os
import re
import requests

BUFFER_API_KEY = os.environ.get("BUFFER_API_KEY", "").strip()
BUFFER_CHANNEL_IDS = os.environ.get("BUFFER_CHANNEL_IDS", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TIKTOK_HANDLE = os.environ.get("TIKTOK_HANDLE", "capitaldecoded13").strip().lstrip("@")

NOTIFIED_FILE = "notified_posts.txt"


def load_notified() -> set:
    if not os.path.exists(NOTIFIED_FILE):
        return set()
    with open(NOTIFIED_FILE, "r", encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}


def save_notified(post_id: str) -> None:
    with open(NOTIFIED_FILE, "a", encoding="utf-8") as f:
        f.write(f"{post_id}\n")


def send_telegram(message: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(
        url,
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "disable_web_page_preview": False,
        },
        timeout=20,
    )
    resp.raise_for_status()


def resolve_latest_tiktok_video_url(handle: str) -> str:
    """
    Fetches the public TikTok profile page from GitHub's US runner and extracts
    the newest direct /video/<id> URL so you never have to open TikTok manually.
    """
    profile_url = f"https://www.tiktok.com/@{handle}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        resp = requests.get(profile_url, headers=headers, timeout=20)
        if resp.ok:
            # Extract all 19-digit TikTok video IDs associated with this handle
            pattern = rf"/@{re.escape(handle)}/video/(\d{{15,22}})"
            matches = re.findall(pattern, resp.text)
            if not matches:
                # Fallback JSON item ID extraction from embedded SSR state
                matches = re.findall(r'"id":"(\d{18,22})"', resp.text)
            if matches:
                # TikTok snowflake IDs increase chronologically; max() gives the newest post
                latest_id = max(matches, key=lambda x: int(x))
                return f"https://www.tiktok.com/@{handle}/video/{latest_id}"
    except Exception as e:
        print(f"TikTok direct URL lookup warning: {e}")

    return profile_url


def buffer_graphql(headers: dict, query: str, variables: dict | None = None) -> dict:
    payload = {"query": query}
    if variables:
        payload["variables"] = variables

    resp = requests.post(
        "https://api.buffer.com",
        headers=headers,
        json=payload,
        timeout=20,
    )
    if not resp.ok:
        raise RuntimeError(f"Buffer HTTP {resp.status_code}: {resp.text[:400]}")

    body = resp.json()
    if body.get("errors"):
        raise RuntimeError(f"Buffer GraphQL errors: {body['errors']}")

    return body.get("data") or {}


def main() -> None:
    if not (BUFFER_API_KEY and BUFFER_CHANNEL_IDS and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        raise ValueError("Missing BUFFER_API_KEY, BUFFER_CHANNEL_IDS, TELEGRAM_BOT_TOKEN, or TELEGRAM_CHAT_ID.")

    channel_ids = [c.strip() for c in BUFFER_CHANNEL_IDS.split(",") if c.strip()]
    first_run = not os.path.exists(NOTIFIED_FILE)
    notified = load_notified()

    headers = {
        "Authorization": f"Bearer {BUFFER_API_KEY}",
        "Content-Type": "application/json",
    }

    org_query = """
    query GetOrgIds {
      account {
        organizations {
          id
        }
      }
    }
    """
    org_data = buffer_graphql(headers, org_query)
    orgs = ((org_data.get("account") or {}).get("organizations")) or []

    for org in orgs:
        org_id = org.get("id")
        if not org_id:
            continue

        posts_query = """
        query GetSentPosts($orgId: OrganizationId!, $channelIds: [ChannelId!]) {
          posts(
            first: 15
            input: {
              organizationId: $orgId
              filter: { status: [sent], channelIds: $channelIds }
            }
          ) {
            edges {
              node {
                id
                channelId
                text
                dueAt
                externalLink
              }
            }
          }
        }
        """
        posts_data = buffer_graphql(
            headers,
            posts_query,
            {"orgId": org_id, "channelIds": channel_ids},
        )
        edges = ((posts_data.get("posts") or {}).get("edges")) or []

        for edge in reversed(edges):
            node = (edge or {}).get("node") or {}
            post_id = node.get("id")
            if not post_id or post_id in notified:
                continue

            save_notified(post_id)
            notified.add(post_id)

            if first_run:
                continue

            ext_link = (node.get("externalLink") or "").strip()
            if ext_link and "/video/" in ext_link:
                live_url = ext_link
            elif "youtu" in ext_link:
                live_url = ext_link
            else:
                live_url = resolve_latest_tiktok_video_url(TIKTOK_HANDLE)

            caption_preview = (node.get("text") or "").strip()[:140]
            msg = (
                f"✅ New Video Published!\n\n"
                f"🔗 Direct Post Link:\n{live_url}\n\n"
                f"📝 Caption: {caption_preview}...\n\n"
                f"Copy the link above and submit on contentrewards.com."
            )
            send_telegram(msg)
            print(f"Sent Telegram alert for post {post_id}: {live_url}")

    if first_run:
        print("Initialized notified_posts.txt with existing sent posts.")


if __name__ == "__main__":
    main()
