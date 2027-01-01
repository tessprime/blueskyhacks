from atproto import Client
import supersecret
import json
from pathlib import Path

HANDLE = supersecret.getSecret("bsky.app", "username")   # e.g. "alice.bsky.social"
APP_PASSWORD = supersecret.getSecret("bsky.app", "api_token")   # app password, not main password
POST = "3m5ldjnz64c2l"
POST_URI = f"at://did:plc:awkrsu65rc42u6abvzrjwuck/app.bsky.feed.post/{POST}"  # post to get quotes for

def get_client():
    client = Client()
    client.login(HANDLE, APP_PASSWORD)
    return client

def iter_all_quotes(client, uri: str, limit: int = 100):
    """
    Yield all PostView objects that quote the given post.
    """
    cursor = None
    while True:
        resp = client.app.bsky.feed.get_quotes(
            params={
                "uri": uri,
                "limit": limit,
                "cursor": cursor,
            }
        )
        for post in resp.posts:
            yield post

        cursor = resp.cursor
        if not cursor:
            break

def download_quotes_to_jsonl(client, uri: str, out_path: str = "quotes.jsonl"):
    path = Path(out_path)
    with path.open("w", encoding="utf-8") as f:
        for post in iter_all_quotes(client, uri):
            # post is an AppBskyFeedDefs.PostView model
            f.write(post.model_dump_json() + "\n")
    print(f"Wrote quotes to {path.resolve()}")

if __name__ == "__main__":
    client = get_client()
    download_quotes_to_jsonl(client, POST_URI)
