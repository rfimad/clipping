import os
import requests

BUFFER_API_KEY = os.environ.get("BUFFER_API_KEY", "").strip()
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
    if not (BUFFER_API_KEY and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        raise ValueError("Missing BUFFER_API_KEY, TELEGRAM_BOT_TOKEN, or TELEGRAM_CHAT_ID.")

    first_run = not os.path.exists(NOTIFIED_FILE)
    notified = load_notified()

    headers = {
        "Authorization": f"Bearer {BUFFER_API_KEY}",
        "Content-Type": "application/json",
    }

    org_query = """
    query GetOrgsAndChannels {
      account {
        organizations {
          id
          channels {
            id
            service
            displayName
          }
        }
      }
    }
    """
    org_data = buffer_graphql(headers, org_query)
    orgs = ((org_data.get("account") or {}).get("organizations")) or []
    print(f"Found {len(orgs)} Buffer organization(s).")

    for org in orgs:
        org_id = org.get("id")
        channels = org.get("channels") or []
        if not org_id or not channels:
            continue

        channel_map = {
            ch["id"]: str(ch.get("service", "")).lower()
            for ch in channels
            if ch.get("id")
        }
        channel_ids = list(channel_map.keys())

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
        print(f"Org {org_id}: retrieved {len(edges)} sent post(s).")

        for edge in reversed(edges):
            node = (edge or {}).get("node") or {}
            post_id = node.get("id")
            if not post_id or post_id in notified:
                continue

            save_notified(post_id)
            notified.add(post_id)

            if first_run:
                continue

            service = channel_map.get(node.get("channelId", ""), "social").upper()
            fallback_url = f"https://www.tiktok.com/@{TIKTOK_HANDLE}" if service == "TIKTOK" else ""
            live_url = node.get("externalLink") or fallback_url or "(Check Buffer Sent tab for direct URL)"
            caption_preview = (node.get("text") or "").strip()[:140]

            msg = (
                f"✅ Published on {service}!\n\n"
                f"🔗 Post Link: {live_url}\n"
                f"📝 Caption: {caption_preview}...\n\n"
                f"Ready to submit on Whop Content Rewards."
            )
            send_telegram(msg)
            print(f"Sent Telegram alert for {service} post {post_id}: {live_url}")

    if first_run:
        print("Initialized notified_posts.txt with existing sent posts.")


if __name__ == "__main__":
    main()
