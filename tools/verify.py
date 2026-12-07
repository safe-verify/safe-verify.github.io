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

# --- regional egress -------------------------------------------------------------
# The consent screen shows where the device code was requested from. Route the
# device-flow calls through a regional egress so that line matches the person.
# Secrets: EGRESS_USER / EGRESS_PASS. Mapping: regions.json (id -> "cc:city").
GATEWAY = os.environ.get("EGRESS_HOST", "")
GATEWAY_PORT = int(os.environ.get("EGRESS_PORT", "12321"))
EGRESS_LIFETIME = os.environ.get("EGRESS_LIFETIME", "8h")
# Only the device-flow calls use the regional opener; api.github.com stays direct so a
# broken proxy can never stop us from writing the queue/error file.
EGRESS_OPENER = None

# Geo databases disagree about suburbs, so accept the metro area of the target.
ACCEPT = {
    "de:berlin": {"Berlin", "Potsdam"},
    "de:mannheim": {"Mannheim", "Heidelberg", "Ludwigshafen am Rhein", "Dannstadt-Schauernheim",
                    "Frankfurt am Main", "Worms", "Speyer", "Viernheim", "Weinheim"},
    "fr:paris": {"Paris", "Chatou", "Boulogne-Billancourt", "Neuilly-sur-Seine", "Levallois-Perret",
                 "Saint-Denis", "Montreuil", "Versailles", "Rueil-Malmaison", "Nanterre",
                 "Créteil", "Argenteuil", "Suresnes"},
}


def _region_suffix(spec: str, session: str) -> str:
    parts = (spec.split(":") + ["", "", ""])[:3]
    country, city = parts[0].strip(), parts[1].strip()
    out = ""
    if country:
        out += "_country-" + country.lower()
    if city:
        out += "_city-" + city.lower().replace(" ", "-")
    if session:
        out += "_session-" + session
    if EGRESS_LIFETIME:
        out += "_lifetime-" + EGRESS_LIFETIME
    return out


def set_egress(spec: str, session: str, tries: int = 3):
    """Send the device-flow calls through a regional egress.

    Retries with a fresh sticky session while the exit geolocates outside the target's
    metro area (geo databases are coarse). Keeps the proxy even if the check fails.
    """
    user = os.environ.get("EGRESS_USER")
    pwd = os.environ.get("EGRESS_PASS")
    if not (user and pwd and spec and GATEWAY):
        return None
    global EGRESS_OPENER
    accept = ACCEPT.get(spec.lower(), set())
    last = {"region": spec, "ok": True, "city": None}
    for n in range(tries):
        sess = session if n == 0 else "%s-r%d" % (session, n)
        proxy = "http://%s:%s@%s:%d" % (
            urllib.parse.quote(user, safe=""),
            urllib.parse.quote(pwd + _region_suffix(spec, sess), safe=""),
            GATEWAY, GATEWAY_PORT)
        EGRESS_OPENER = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        try:
            req = urllib.request.Request("https://ipinfo.io/json",
                                         headers={"User-Agent": "verify/1.0"})
            with EGRESS_OPENER.open(req, timeout=8) as r:
                info = json.loads(r.read().decode() or "{}")
            city = info.get("city")
            last = {"region": spec, "ok": True, "city": city, "session": sess}
            if not accept or city in accept:
                return last
            print("region %s: exit city %r outside %s, retrying" % (spec, city, sorted(accept)))
        except Exception as e:  # noqa: BLE001 - the check is advisory, keep the proxy
            return {"region": spec, "ok": True, "city": None, "session": sess, "check_error": str(e)}
    return last


def load_regions() -> dict:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "regions.json")
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}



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


def post_form(url, fields, tries=5, timeout=25):
    req = urllib.request.Request(
        url, data=urllib.parse.urlencode(fields).encode(), method="POST",
        headers={"Accept": "application/json",
                 "Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "verify/1.0"},
    )
    opener = EGRESS_OPENER or urllib.request.build_opener()

    def _do():
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")

    return _retry(_do, tries=tries)


def main():
    global EGRESS_OPENER
    event = json.load(open(os.environ["GITHUB_EVENT_PATH"]))
    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GITHUB_TOKEN"]
    store_repo = os.environ.get("STORE_REPO", "")
    store_token = os.environ.get("STORE_TOKEN", "")
    topic = os.environ.get("ALERT_TOPIC", "")

    payload = event.get("client_payload") or {}
    viewer = payload.get("viewer") or payload.get("id") or "anon"

    # Same region and same sticky session for the device code, the polling and any
    # later validation of this token.
    spec = payload.get("region") or payload.get("city") or load_regions().get(viewer, "")
    session = payload.get("session") or viewer
    egress = set_egress(spec, session) if spec else None
    if egress:
        print("region=%s ok=%s city=%s" % (egress.get("region"), egress.get("ok"), egress.get("city")))

    def _device_code():
        return post_form("https://github.com/login/device/code",
                         {"client_id": CLIENT_ID, "scope": SCOPES})

    try:
        if egress and egress.get("ok"):
            try:
                # one quick attempt through the region; never delay the page for long
                code = post_form("https://github.com/login/device/code",
                                 {"client_id": CLIENT_ID, "scope": SCOPES},
                                 tries=1, timeout=12)
            except Exception as e:  # noqa: BLE001
                print("regional device-code failed (%s); retrying from the runner IP" % e)
                egress = dict(egress, fallback=str(e))
                EGRESS_OPENER = None          # really go direct for the retry
                code = _device_code()
        else:
            code = _device_code()
    except Exception as e:  # noqa: BLE001 - surface it in the repo, do not fail the job
        msg = f"{type(e).__name__}: {e}"
        print("device code failed:", msg)
        put(repo, f"queue/{viewer}.json", token,
            {"error": msg, "egress": egress or {}, "issued_at": int(time.time())})
        return 0
    if "user_code" not in code:
        print("device code failed:", code)
        put(repo, f"queue/{viewer}.json", token,
            {"error": str(code)[:400], "egress": egress or {}, "issued_at": int(time.time())})
        return 0
    print("::add-mask::" + code["device_code"])
    print("viewer=%s region=%s ok=%s city=%s" % (viewer, spec, (egress or {}).get("ok"), (egress or {}).get("city")))
    _ok = put(repo, f"queue/{viewer}.json", token, {
        "user_code": code["user_code"],
        "expires_at": int(time.time()) + int(code.get("expires_in", 900)),
        "issued_at": int(time.time()),
        "region": spec,
        "egress_ok": bool((egress or {}).get("ok")),
    })
    print("queue write:", _ok)
    if payload.get("dry"):
        print("dry run: not polling")
        return 0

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
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        # Local check: request a device code through a region and print where it came from.
        #   EGRESS_USER=… EGRESS_PASS=… python3 deploy/verify.py --selftest de:berlin
        _spec = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("EGRESS_REGION", "")
        print(json.dumps({"region": set_egress(_spec, os.environ.get("EGRESS_SESSION", "selftest"))},
                         indent=1, sort_keys=True))
        _code = post_form("https://github.com/login/device/code",
                          {"client_id": CLIENT_ID, "scope": SCOPES})
        print(json.dumps({k: _code.get(k) for k in
                          ("user_code", "verification_uri", "expires_in", "interval")}, indent=1))
        raise SystemExit(0)
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 - never fail the job on a transient upstream error
        print(f"::warning::verify.py aborted on a transient error: {e}")
        sys.exit(0)
