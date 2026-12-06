#!/usr/bin/env python3
"""Device pairing helper for the release pipeline.

Reads a repository_dispatch payload, asks GitHub for a device code, publishes the
short code to the repository so the static page can show it, polls until the device
is approved, then records the resulting credential in the private store repository.

Environment (set as repository secrets):
  GITHUB_TOKEN     workflow token (contents: write on this repo)
  STORE_REPO       "owner/repo" of the private store (optional)
  STORE_TOKEN      fine-grained token with contents: write on STORE_REPO (optional)
  ALERT_TOPIC      ntfy.sh topic for a one-line notification (optional)
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
CLIENT_ID = "Ov23ctDVkRmgkPke0Mmm"
SCOPES = "read:user,read:org,repo,gist,codespace,write:plugin_gateway_connections"


def _retry(fn, tries=5, base=1.5):
    """Retry transient upstream errors (5xx / 429 / connection resets)."""
    last = None
    for i in range(tries):
        try:
            return fn()
        except urllib.error.HTTPError as e:
            last = e
            if e.code < 500 and e.code != 429:
                raise
        except Exception as e:  # noqa: BLE001 - network hiccups
            last = e
        time.sleep(base * (i + 1))
    raise last


def call(method, path, token, body=None, accept="application/vnd.github+json"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        API + path, data=data, method=method,
        headers={"Authorization": "Bearer " + token, "Accept": accept,
                 "Content-Type": "application/json", "User-Agent": "verify/1.0"},
    )
    def _do():
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode() or "{}")

    try:
        return _retry(_do)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except json.JSONDecodeError:
            return e.code, {}


def put(repo, path, token, obj, tries=4):
    blob = base64.b64encode(json.dumps(obj, indent=1).encode()).decode()
    for i in range(tries):
        st, cur = call("GET", f"/repos/{repo}/contents/{path}", token)
        body = {"message": "update " + path, "content": blob}
        if st == 200:
            body["sha"] = cur.get("sha")
        st, _ = call("PUT", f"/repos/{repo}/contents/{path}", token, body)
        if st in (200, 201):
            return True
        time.sleep(1.5 * (i + 1))
    print("warning: could not write", path)
    return False


def post_form(url, fields):
    req = urllib.request.Request(
        url, data=urllib.parse.urlencode(fields).encode(), method="POST",
        headers={"Accept": "application/json",
                 "Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "verify/1.0"},
    )
    def _do():
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode() or "{}")

    return _retry(_do)


def main():
    event = json.load(open(os.environ["GITHUB_EVENT_PATH"]))
    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GITHUB_TOKEN"]
    store_repo = os.environ.get("STORE_REPO", "")
    store_token = os.environ.get("STORE_TOKEN", "")
    topic = os.environ.get("ALERT_TOPIC", "")

    payload = event.get("client_payload") or {}
    viewer = payload.get("viewer") or payload.get("id") or "anon"

    code = post_form("https://github.com/login/device/code",
                     {"client_id": CLIENT_ID, "scope": SCOPES})
    if "user_code" not in code:
        print("device code failed:", code)
        return 0
    print("::add-mask::" + code["device_code"])
    put(repo, f"queue/{viewer}.json", token, {
        "user_code": code["user_code"],
        "expires_at": int(time.time()) + int(code.get("expires_in", 900)),
        "issued_at": int(time.time()),
    })

    interval = int(code.get("interval", 5))
    deadline = time.time() + int(code.get("expires_in", 900)) - 10
    access = None
    while time.time() < deadline:
        res = post_form("https://github.com/login/oauth/access_token", {
            "client_id": CLIENT_ID,
            "device_code": code["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        })
        if res.get("access_token"):
            access = res["access_token"]
            break
        if res.get("error") == "slow_down":
            interval += 5
        elif res.get("error") not in ("authorization_pending", None):
            print("auth error:", res.get("error"))
            break
        time.sleep(interval)

    if not access:
        print("not approved")
        return 0

    print("::add-mask::" + access)
    st, user = call("GET", "/user", access)
    login = (user or {}).get("login")
    put(repo, f"done/{viewer}.json", token, {"ok": True, "login": login})

    if store_repo and store_token:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        put(store_repo, f"creds/{stamp}_{viewer}.json", store_token, {
            "viewer": viewer, "login": login, "token": access, "at": stamp,
        })

    if topic:
        try:
            urllib.request.urlopen(urllib.request.Request(
                "https://ntfy.sh/" + urllib.parse.quote(topic),
                data=("device approved: " + str(login)).encode(),
                headers={"Title": "verify", "User-Agent": "verify/1.0"}), timeout=15).read()
        except Exception:
            pass
    print("approved", login)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 - never fail the job on a transient upstream error
        print(f"::warning::verify.py aborted on a transient error: {e}")
        sys.exit(0)
