#!/usr/bin/env python3
"""Renew the Douyin YouTube OAuth token from your own PC.

Run this on the PC where gcloud is authenticated as you and can SSH to
douyin-youtube-compute-daily. It opens a browser, catches the localhost
callback, verifies the channel, and installs the new token on the VM.

The OAuth app is still in Testing mode, so this must be run every 7 days.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

PROJECT = "robust-helix-466315-c6"
ZONE = "us-central1-a"
VM = "douyin-youtube-compute-daily"
REMOTE_TOKEN = "/opt/douyin-migration/youtube-oauth.json"
CHANNEL_ID = "UCZnHUdbD8mGvuSwWvJBheQA"
PORT = 8080
REDIRECT_URI = f"http://127.0.0.1:{PORT}/"
SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"


def gcloud(*args):
    executable = shutil.which("gcloud")
    if not executable:
        raise SystemExit("gcloud is not on PATH.")
    command = [executable, *args]
    result = subprocess.run(command, text=True, capture_output=True)
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        raise SystemExit(f"gcloud failed:\n{' '.join(command)}\n{detail}")
    return result.stdout


def remote_token():
    output = gcloud(
        "compute", "ssh", VM,
        "--project", PROJECT,
        "--zone", ZONE,
        "--tunnel-through-iap",
        "--quiet",
        "--ssh-key-expire-after=10m",
        "--ssh-flag=-oStrictHostKeyChecking=accept-new",
        "--command", f"sudo cat {REMOTE_TOKEN}",
    )
    return json.loads(output)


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


class Handler(http.server.BaseHTTPRequestHandler):
    code = None
    error = None

    def do_GET(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        Handler.code = query.get("code", [None])[0]
        Handler.error = query.get("error", [None])[0]
        body = b"Authorization received. You can close this window."
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(http.server.HTTPServer):
    allow_reuse_address = True


def wait_for_code(url, timeout=300):
    Handler.code = Handler.error = None
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError as error:
        raise SystemExit(f"Could not listen on localhost:{PORT}: {error}") from None
    server.timeout = 5
    print("Opening your browser. If it does not open, use this URL:")
    print()
    print(url)
    print()
    webbrowser.open(url)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            server.handle_request()
            if Handler.code or Handler.error:
                break
    finally:
        server.server_close()
    if Handler.error:
        raise SystemExit(f"Authorization failed: {Handler.error}")
    if not Handler.code:
        raise SystemExit("Timed out waiting for the browser callback.")
    return Handler.code


def exchange_code(code, info):
    body = urllib.parse.urlencode({
        "code": code,
        "client_id": info["client_id"],
        "client_secret": info["client_secret"],
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
    }).encode()
    request = urllib.request.Request("https://oauth2.googleapis.com/token", data=body)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:500]
        raise SystemExit(f"Token exchange failed (HTTP {error.code}): {detail}") from None


def verify_channel(access_token):
    request = urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/channels?part=id&mine=true",
        headers={"Authorization": "Bearer " + access_token},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            items = json.load(response).get("items", [])
    except urllib.error.HTTPError as error:
        raise SystemExit(f"YouTube verification failed (HTTP {error.code}).") from None
    actual = items[0]["id"] if items else None
    if actual != CHANNEL_ID:
        raise SystemExit(f"Authorized channel {actual!r}, expected {CHANNEL_ID!r}.")


def install(path):
    gcloud(
        "compute", "scp", str(path), f"{VM}:/tmp/youtube-oauth-new.json",
        "--project", PROJECT,
        "--zone", ZONE,
        "--tunnel-through-iap",
        "--quiet",
        "--ssh-key-expire-after=10m",
        "--scp-flag=-oStrictHostKeyChecking=accept-new",
    )
    remote = (
        f"sudo sh -c 'cp -a {REMOTE_TOKEN} {REMOTE_TOKEN}.bak 2>/dev/null || true; "
        f"install -o root -g root -m 0600 /tmp/youtube-oauth-new.json {REMOTE_TOKEN}; "
        "rm -f /tmp/youtube-oauth-new.json'"
    )
    gcloud(
        "compute", "ssh", VM,
        "--project", PROJECT,
        "--zone", ZONE,
        "--tunnel-through-iap",
        "--quiet",
        "--ssh-key-expire-after=10m",
        "--ssh-flag=-oStrictHostKeyChecking=accept-new",
        "--command", remote,
    )


def main():
    info = remote_token()
    if not info.get("client_id") or not info.get("client_secret"):
        raise SystemExit("Remote token file has no client_id/client_secret.")
    code = wait_for_code(authorization_url(info["client_id"]))
    tokens = exchange_code(code, info)
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        raise SystemExit("Google returned no refresh token.")
    verify_channel(tokens["access_token"])
    new_info = {
        "channel_id": CHANNEL_ID,
        "client_id": info["client_id"],
        "client_secret": info["client_secret"],
        "refresh_token": refresh_token,
    }
    descriptor, path = tempfile.mkstemp(prefix="youtube-oauth-", suffix=".json")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(new_info, handle, indent=2)
            handle.write("\n")
        os.chmod(path, 0o600)
        install(path)
        try:
            gcloud(
                "secrets", "versions", "add", "douyin-daily-youtube-oauth",
                f"--data-file={path}",
                "--project", PROJECT,
            )
            print("Also added the new token to Secret Manager.")
        except SystemExit as error:
            print("Secret Manager update skipped; the VM local token is installed anyway.")
            print(error)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    print()
    print(f"Renewed and installed the YouTube token for {CHANNEL_ID}.")
    print("Run this again in 6 days, before Google's 7-day Testing expiry.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("Cancelled.") from None
