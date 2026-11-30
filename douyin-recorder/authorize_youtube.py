#!/usr/bin/env python3
"""Re-authorize the Douyin YouTube relay and install a fresh refresh token.

Run on the recorder VM (as root) with the recorder venv:

    /opt/douyin-migration/.venv/bin/python /opt/douyin-migration/authorize_youtube.py

It prints a Google authorization URL, asks for the code Google shows after
consent, verifies that the signed-in channel is the expected one, writes a
0600 ``youtube-oauth.json`` next to this script, and tries to add a new
Secret Manager version. The local file is used immediately by compute_entry.py,
so the recorder can run even if the service account cannot add a secret version.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request

PROJECT = "robust-helix-466315-c6"
SECRET = "douyin-daily-youtube-oauth"
SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
REDIRECT_URI = "urn:ietf:wg:oauth:2.0:oob"
SECRET_URL = (
    f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}"
    f"/secrets/{SECRET}/versions/latest:access"
)
LOCAL_PATH = Path(__file__).resolve().with_name("youtube-oauth.json")


def request_json(url, data=None, headers=None):
    request = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")[:800]
        raise RuntimeError(f"HTTP {error.code}: {body}") from None


def metadata_token():
    return request_json(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
    )["access_token"]


def load_current():
    if LOCAL_PATH.is_file():
        return json.loads(LOCAL_PATH.read_text(encoding="utf-8")), "local file"
    token = metadata_token()
    payload = request_json(SECRET_URL, headers={"Authorization": "Bearer " + token})
    return json.loads(base64.b64decode(payload["payload"]["data"]).decode()), "Secret Manager"


def authorization_url(client_id):
    query = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
    })
    return "https://accounts.google.com/o/oauth2/v2/auth?" + query


def exchange_code(code, info):
    body = urllib.parse.urlencode({
        "code": code,
        "client_id": info["client_id"],
        "client_secret": info["client_secret"],
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
    }).encode()
    return request_json("https://oauth2.googleapis.com/token", data=body)


def verify_channel(access_token, expected_channel):
    request = urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/channels?part=id&mine=true",
        headers={"Authorization": "Bearer " + access_token},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        items = json.load(response).get("items", [])
    actual = items[0]["id"] if items else None
    if actual != expected_channel:
        raise RuntimeError(f"Authorized channel {actual!r} does not match {expected_channel!r}")


def store_local(info):
    temporary = LOCAL_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, LOCAL_PATH)
    print(f"Saved {LOCAL_PATH} (mode 0600)")


def add_secret_version(info):
    body = json.dumps({
        "payload": {"data": base64.b64encode(json.dumps(info).encode()).decode()},
    }).encode()
    token = metadata_token()
    result = request_json(
        f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}/secrets/{SECRET}:addVersion",
        data=body,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    print(f"Added Secret Manager version: {result.get('name', 'unknown')}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--code", help="Authorization code from Google (skips the prompt)")
    parser.add_argument("--url-only", action="store_true", help="Only print the authorization URL")
    parser.add_argument("--no-secret-update", action="store_true", help="Only write the local token file")
    parser.add_argument("--client-id")
    parser.add_argument("--client-secret")
    parser.add_argument("--channel-id")
    args = parser.parse_args()

    if args.client_id and args.client_secret and args.channel_id:
        info = {"client_id": args.client_id, "client_secret": args.client_secret,
                "channel_id": args.channel_id}
        source = "arguments"
    else:
        info, source = load_current()

    print(f"Using OAuth client info from {source}.")
    url = authorization_url(info["client_id"])
    print("Open this URL, sign in with the account that owns the YouTube channel,")
    print("approve access, then copy the code Google shows:")
    print()
    print(url)
    print()
    if args.url_only:
        return

    code = args.code
    if not code:
        if sys.stdin.isatty():
            code = input("Authorization code: ")
        else:
            code = sys.stdin.readline()
    code = (code or "").strip()
    if not code:
        raise SystemExit("No authorization code provided.")
    tokens = exchange_code(code, info)
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        raise SystemExit("Google did not return a refresh token. Re-run with prompt=consent.")
    verify_channel(tokens["access_token"], info["channel_id"])
    print(f"Verified channel {info['channel_id']}.")
    new_info = {
        "channel_id": info["channel_id"],
        "client_id": info["client_id"],
        "client_secret": info["client_secret"],
        "refresh_token": refresh_token,
    }
    store_local(new_info)
    if not args.no_secret_update:
        try:
            add_secret_version(new_info)
        except Exception as error:
            print(f"Secret Manager update failed: {type(error).__name__}: {error}")
            print("The recorder will use the local file above. Update the secret manually if desired.")
    print("Re-authorization complete.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"Authorization failed: {type(error).__name__}: {error}") from None
