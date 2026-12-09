"""One-time sign-in for The Civil Side's YouTube stats.

Run this ONCE on your own PC. It opens a browser, you sign in with the Google
account that owns The Civil Side, and it prints the three values to paste into
GitHub as secrets.

    pip install google-auth-oauthlib
    python yt_auth.py path\\to\\client_secret.json

Never upload client_secret.json or the printed values to the repo, a chat or a
doc. They go only into GitHub > Settings > Secrets and variables > Actions.
"""
import json
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",       # your videos, competitors' public stats
    "https://www.googleapis.com/auth/yt-analytics.readonly",  # your YouTube Studio numbers
]


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("Usage: python yt_auth.py path\\to\\client_secret.json")
    path = sys.argv[1]

    flow = InstalledAppFlow.from_client_secrets_file(path, SCOPES)
    # access_type=offline + prompt=consent makes Google return a refresh token.
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if not creds.refresh_token:
        sys.exit("Google did not return a refresh token. Remove the app at "
                 "https://myaccount.google.com/connections and run this again.")

    with open(path, encoding="utf-8") as f:
        info = json.load(f)
    client = info.get("installed") or info.get("web") or {}

    print("\nSigned in. Add these three as GitHub Actions secrets:\n")
    print(f"YT_CLIENT_ID      = {client.get('client_id', '(see client_secret.json)')}")
    print(f"YT_CLIENT_SECRET  = {client.get('client_secret', '(see client_secret.json)')}")
    print(f"YT_REFRESH_TOKEN  = {creds.refresh_token}")
    print("\nThen close this window. Don't save these anywhere else.")


if __name__ == "__main__":
    main()
