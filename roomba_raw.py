#!/usr/bin/env python3
"""Read-only raw data recorder for iRobot Roomba (Combo j7 / RCA-Y1 etc.).

Talks to the robot over its local MQTT interface (TLS, port 8883). Every
subcommand except `send` is read-only and publishes nothing.

Subcommands:
  discover   find robots on the LAN (UDP broadcast on port 5678)
  password   fetch the local password (hold HOME on the dock first)
  cloud-password  get it via iRobot account login (models that refuse the above)
  cloud-history   read-only mission history / parts from the iRobot cloud
  watch      print mop-related fields live as they change
  record     save every MQTT message to a JSONL file
  report     turn a JSONL recording into an HTML report
  send       start a mop-only job / pause / resume / dock (asks before sending)
  set        write one setting via delta (asks before sending)
  snapshot   save the full current state (incl. black-box counters) to JSON
  diag       quick text check: did it really mop? (tank level etc.)

Only needs Python 3.9+ and paho-mqtt (pip install paho-mqtt).
"""

from __future__ import annotations

import argparse
import json
import re
import os
import signal
import socket
import ssl
import struct
import sys
import time
from datetime import datetime
from pathlib import Path

CONFIG_PATH = Path(
    os.environ.get("ROOMBA_RAW_CONFIG", Path.home() / ".config" / "roomba-raw" / "config.json")
)
MQTT_PORT = 8883
DISCOVERY_PORT = 5678

# Fields that matter when checking mopping behaviour. "a.b" means nested.
MOP_FIELDS = [
    "cleanMissionStatus.phase",
    "cleanMissionStatus.cycle",
    "cleanMissionStatus.operatingMode",
    "cleanMissionStatus.mssnM",
    "cleanMissionStatus.sqft",
    "cleanMissionStatus.error",
    "cleanMissionStatus.notReady",
    "cleanMissionStatus.initiator",
    "detectedPad",
    "padWetness",
    "rankOverlap",
    "tankLvl",
    "tankPresent",
    "lidOpen",
    "mopReady",
    "noAutoPasses",
    "twoPass",
    "carpetBoost",
    "vacHigh",
    "openOnly",
    "binFull",
    "dock",
    "lastCommand",
    "batPct",
    # robot's own "black box" counters. bbpause.pauses = last 10 pause
    # reasons, newest first (error codes such as 1008 = mop arm stalled)
    "bbpause",
    "bbrun",
    "bbrstinfo",
    "bbmssn",
    "cleanMissionStatus.nMssn",
    "cleanMissionStatus.missionId",
]

BLACKBOX_FIELDS = ["bbpause", "bbrun", "bbrstinfo", "bbmssn", "bbchg", "bbswitch"]  # bbsys/bbnav change all the time


# --------------------------------------------------------------------------
# config / tls helpers


def load_config() -> dict:
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text())
    return {}


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    try:
        CONFIG_PATH.chmod(0o600)
    except OSError:
        pass


def tls_context() -> ssl.SSLContext:
    """The robot uses a self-signed cert and old ciphers; be permissive."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.set_ciphers("DEFAULT:!DH:@SECLEVEL=0")
    except ssl.SSLError:
        ctx.set_ciphers("DEFAULT:!DH")
    ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    return ctx


def resolve(args) -> tuple[str, str, str]:
    cfg = load_config()
    ip = getattr(args, "ip", None) or cfg.get("ip")
    blid = getattr(args, "blid", None) or cfg.get("blid")
    pw = getattr(args, "password", None) or cfg.get("password")
    missing = [n for n, v in (("ip", ip), ("blid", blid), ("password", pw)) if not v]
    if missing:
        sys.exit(
            f"missing {', '.join(missing)}. Run `discover` and `password` first, "
            f"or pass --ip/--blid/--password."
        )
    return ip, blid, pw


def get_path(d: dict, dotted: str):
    cur = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def deep_merge(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = v


def reported_of(payload) -> dict | None:
    """Extract the 'reported' dict from a shadow update payload."""
    if isinstance(payload, dict):
        st = payload.get("state")
        if isinstance(st, dict) and isinstance(st.get("reported"), dict):
            return st["reported"]
    return None


# --------------------------------------------------------------------------
# discover


def cmd_discover(args) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.settimeout(0.5)
    target = args.ip or "255.255.255.255"
    for _ in range(5):
        sock.sendto(b"irobotmcs", (target, DISCOVERY_PORT))
    found = {}
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        if data == b"irobotmcs":
            continue  # our own broadcast echoed back
        try:
            info = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            continue
        host = info.get("hostname", "")
        if "-" not in host:
            continue
        info["blid"] = host.split("-", 1)[1]
        found[info.get("mac", addr[0])] = info
    if not found:
        print("no robot answered. Is the phone on the same Wi-Fi (2.4GHz/same subnet)?")
        return
    for info in found.values():
        print(json.dumps(info, indent=2, ensure_ascii=False))
    if len(found) == 1 or args.save:
        info = next(iter(found.values()))
        cfg = load_config()
        cfg.update({"ip": info.get("ip"), "blid": info["blid"],
                    "name": info.get("robotname"), "sku": info.get("sku"),
                    "sw": info.get("sw")})
        save_config(cfg)
        print(f"saved ip/blid to {CONFIG_PATH}")


# --------------------------------------------------------------------------
# password


def cmd_password(args) -> None:
    cfg = load_config()
    ip = args.ip or cfg.get("ip")
    if not ip:
        sys.exit("no ip. Run `discover` first or pass --ip.")
    print("Robot must be on the dock. Hold HOME ~2s until it plays tones, then release.")
    if not args.yes:
        input("Press Enter right after the tones... ")
    raw = b""
    with socket.create_connection((ip, args.port), timeout=10) as s:
        with tls_context().wrap_socket(s) as ts:
            ts.sendall(bytes.fromhex("f005efcc3b2900"))
            want = 35
            while len(raw) < want + 2:
                chunk = ts.recv(1024)
                if not chunk:
                    break
                if chunk == bytes.fromhex("f005efcc3b2903"):
                    sys.exit("robot says: password only available from the iRobot cloud.\n"
                             "Run: python roomba_raw.py cloud-password")
                raw += chunk
                if len(raw) >= 2:
                    want = raw[1]
    if len(raw) <= 7:
        sys.exit("no password received. Hold HOME until the tones and try again.")
    pw = raw[7:].decode("utf-8", "replace").rstrip("\x00")
    cfg.update({"ip": ip, "password": pw})
    if args.blid:
        cfg["blid"] = args.blid
    save_config(cfg)
    print(f"password saved to {CONFIG_PATH}")


def _http_json(url: str, data: bytes | None = None, headers: dict | None = None) -> dict:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        sys.exit(f"HTTP {e.code} from {url.split('?')[0]}: {body}")


def cloud_login(args) -> tuple[dict, dict]:
    """Endpoint discovery -> Gigya accounts.login -> iRobot /v2/login.

    Same flow as dorita980's get-roomba-password-cloud. Returns
    (deployment, login answer). The iRobot account password is used for
    this one request and never saved."""
    import getpass
    import urllib.parse

    email = args.email or input("iRobot account email: ").strip()
    secret = os.environ.get("IROBOT_PASSWORD") or getpass.getpass("iRobot account password: ")

    cc = args.country.upper()
    disc = _http_json(f"https://disc-prod.iot.irobotapi.com/v1/discover/endpoints?country_code={cc}")
    if "gigya" not in disc and cc != "US":
        print(f"no login settings for {cc}, falling back to US", file=sys.stderr)
        cc = "US"
        disc = _http_json("https://disc-prod.iot.irobotapi.com/v1/discover/endpoints?country_code=US")
    gig = disc.get("gigya") or {}
    deps = disc.get("deployments") or {}
    dep = deps.get(disc.get("current_deployment")) or next(
        (deps[k] for k in sorted(deps, reverse=True) if isinstance(deps[k], dict) and deps[k].get("httpBase")), {})
    http_base = dep.get("httpBase") or disc.get("httpBase")
    if not gig.get("api_key") or not gig.get("datacenter_domain") or not http_base:
        sys.exit(f"unexpected discovery answer: {fmt(disc)[:300]}")

    print(f"country={cc} login server=accounts.{gig['datacenter_domain']} api={http_base}", file=sys.stderr)
    form = urllib.parse.urlencode({
        "apiKey": gig["api_key"], "loginID": email, "password": secret,
        "targetEnv": "mobile", "format": "json",
    }).encode()
    g = _http_json(f"https://accounts.{gig['datacenter_domain']}/accounts.login", form,
                   {"Content-Type": "application/x-www-form-urlencoded"})
    if g.get("errorCode", 0) != 0 or not g.get("UID"):
        hint = ""
        if g.get("errorCode") == 403042:
            hint = ("\n-> email/password was rejected. If you sign in to the iRobot app with Google/Apple/LINE,"
                    " the account has no password: set one via 'forgot password' in the app, then retry."
                    "\n-> or try another region: --country US / --country EU")
        if g.get("errorCode") == 403120:
            hint = ("\n-> account is temporarily locked after failed logins. Unlock/reset it from the"
                    " iRobot app or the email iRobot sent, wait a bit, then retry once.")
        sys.exit(f"iRobot login failed: {g.get('errorCode')} {g.get('errorMessage') or ''} {g.get('errorDetails') or ''}{hint}")

    body = json.dumps({
        "app_id": IROBOT_APP_ID,
        "assume_robot_ownership": 0,
        "gigya": {"signature": g["UIDSignature"], "timestamp": g["signatureTimestamp"], "uid": g["UID"]},
    }).encode()
    res = _http_json(f"{http_base}/v2/login", body, {"Content-Type": "application/json"})
    return dep, res


IROBOT_APP_ID = "ANDROID-C7FB240E-DF34-42D7-AE4E-A8C17079A294"


def pick_robot(args, robots: dict) -> str:
    want = args.blid or load_config().get("blid")
    for blid, r in robots.items():
        print(f"robot \"{r.get('name')}\" sku={r.get('sku')} sw={r.get('softwareVer')} blid={blid}", file=sys.stderr)
    pick = want if want in robots else (next(iter(robots)) if len(robots) == 1 else None)
    if pick is None:
        sys.exit("several robots; run again with --blid <one of the above>")
    return pick


def cmd_cloud_password(args) -> None:
    """Log in to the iRobot cloud once and read the robot's local password."""
    _, res = cloud_login(args)
    robots = res.get("robots") or {}
    if not robots:
        sys.exit(f"no robots in the account answer: {fmt({k: v for k, v in res.items() if k != 'credentials'})[:300]}")
    pick = pick_robot(args, robots)
    cfg = load_config()
    cfg.update({"blid": pick, "password": robots[pick].get("password")})
    if robots[pick].get("name"):
        cfg["name"] = robots[pick]["name"]
    save_config(cfg)
    print(f"saved blid/password of \"{robots[pick].get('name')}\" to {CONFIG_PATH}")


def sigv4_headers(creds: dict, method: str, url: str, query: dict) -> dict:
    """AWS SigV4 for iRobot's API gateway (service execute-api), as
    roombapy-prime / ha_roomba_plus sign the Classic REST calls."""
    import hashlib
    import hmac
    import urllib.parse
    from datetime import datetime, timezone

    u = urllib.parse.urlparse(url)
    region = creds["CognitoId"].split(":")[0]
    now = datetime.now(timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    qs = "&".join(f"{urllib.parse.quote(k, safe='~')}={urllib.parse.quote(str(query[k]), safe='~')}"
                  for k in sorted(query))
    hdr = {"accept": "application/json", "content-type": "application/json", "host": u.netloc,
           "user-agent": "aws-sdk-iOS/2.27.6 iOS/18.0.1 en_US", "x-amz-date": amz_date}
    names = sorted(hdr)
    creq = "\n".join([method, urllib.parse.quote(u.path, safe="/"), qs,
                      "".join(f"{k}:{hdr[k]}\n" for k in names), ";".join(names),
                      hashlib.sha256(b"").hexdigest()])
    scope = f"{day}/{region}/execute-api/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(creq.encode()).hexdigest()])

    def h(k, m):
        return hmac.new(k, m.encode(), hashlib.sha256).digest()
    key = h(h(h(h(f"AWS4{creds['SecretKey']}".encode(), day), region), "execute-api"), "aws4_request")
    sig = hmac.new(key, sts.encode(), hashlib.sha256).hexdigest()
    hdr["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={creds['AccessKeyId']}/{scope}, "
                            f"SignedHeaders={';'.join(names)}, Signature={sig}")
    hdr["x-amz-security-token"] = creds["SessionToken"]
    return hdr


def _signed_get(creds: dict, url: str, query: dict):
    import urllib.error
    import urllib.parse
    import urllib.request
    full = url + ("?" + urllib.parse.urlencode(query) if query else "")
    req = urllib.request.Request(full, headers=sigv4_headers(creds, "GET", url, query))
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            text = r.read().decode("utf-8")
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as e:
        return {"_http_error": e.code, "_body": e.read().decode("utf-8", "replace")[:500]}
    except Exception as e:  # noqa: BLE001 - keep going with the other endpoints
        return {"_error": f"{type(e).__name__}: {e}"}


HISTORY_KEYWORDS = re.compile(
    r"pad|actuat|mob|psm|encoder|stall|brake|pump|water|wet|tank|fluid|mop|scrub|"
    r"error|err|pause|result|done|reason|fault|1008|1007|213|215", re.I)


def _walk(o, path=""):
    if isinstance(o, dict):
        for k, v in o.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from _walk(v, f"{path}[{i}]")
    else:
        yield path, o


def _strip_ids(o):
    if isinstance(o, dict):
        return {k: _strip_ids(v) for k, v in o.items()
                if not re.search(r"pmapv?Id|pmaps|robot_id|confPmapvId", k)}
    if isinstance(o, list):
        return [_strip_ids(v) for v in o]
    return o


def cmd_cloud_events(args) -> None:
    """Offline: print each mission's timeline events (wetOut, error, pause...)
    from a file saved by cloud-history. No login."""
    data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    hist = data.get("missionhistory_all")
    if not isinstance(hist, list) or not hist:
        hist = data.get("missionhistory") or []
    want = set(args.type.split(",")) if args.type else None
    for m in hist[: args.show]:
        if not isinstance(m, dict):
            continue
        t = m.get("startTime")
        when = time.strftime("%m-%d %H:%M", time.localtime(t)) if isinstance(t, (int, float)) else t
        tl = m.get("timeline") or {}
        print(f"\n## {when} done={m.get('done_raw')} pauseId={m.get('pauseId')} dur={m.get('durationM')}m "
              f"oModeStats={fmt(m.get('oModeStats'))}")
        t0 = tl.get("startTime") or t
        evs = [e for e in (tl.get("finEvents") or []) if isinstance(e, dict)]
        evs.sort(key=lambda e: e.get("ts") if isinstance(e.get("ts"), (int, float)) else 0)
        for ev in evs:
            if want and ev.get("type") not in want:
                continue
            et = ev.get("ts") or ev.get("startTime") or ev.get("time")
            rel = f"+{(et - t0) / 60:5.1f}m " if isinstance(et, (int, float)) and isinstance(t0, (int, float)) else ""
            print(f"  {rel}{fmt(_strip_ids(ev))[:args.width]}")
    if args.keys:
        types = {}
        for m in hist:
            for ev in ((m or {}).get("timeline") or {}).get("finEvents") or []:
                if isinstance(ev, dict):
                    types.setdefault(ev.get("type"), set()).update(
                        p for p, _ in _walk(_strip_ids(ev)))
        print("\n== event types and their fields ==")
        for k in sorted(types, key=str):
            print(f"{k}: {', '.join(sorted(types[k]))}")


def cmd_cloud_history(args) -> None:
    """Read-only: mission history, parts and robot info from iRobot's cloud,
    saved as raw JSON, then list every field whose name looks related to
    the pad / pump / errors."""
    dep, res = cloud_login(args)
    robots = res.get("robots") or {}
    creds = res.get("credentials") or {}
    base = (dep.get("httpBaseAuth") or "").rstrip("/")
    if not robots or not creds.get("SecretKey") or not base:
        sys.exit("login answer has no robots / credentials / httpBaseAuth")
    blid = pick_robot(args, robots)

    out = {"robot": {k: v for k, v in robots[blid].items() if k != "password"}}
    calls = {
        "missionhistory": (f"{base}/v1/{blid}/missionhistory",
                           {"app_id": IROBOT_APP_ID, "filterType": "omit_quickly_canceled_not_scheduled",
                            "supportedDoneCodes": "dndEnd,returnHomeEnd", "count": "100"}),
        "missionhistory_all": (f"{base}/v1/{blid}/missionhistory",
                               {"maxReports": str(args.count), "supportedDoneCodes": "dndEnd,returnHomeEnd"}),
        "parts": (f"{base}/v1/robots/{blid}/parts", {}),
    }
    for name, (url, q) in calls.items():
        print(f"GET {url.replace(blid, '<blid>').split('//', 1)[-1]} ...", file=sys.stderr)
        out[name] = _signed_get(creds, url, q)
        d = out[name]
        n = len(d) if isinstance(d, list) else ("error " + str(d.get("_http_error") or d.get("_error"))
                                                if isinstance(d, dict) and ("_http_error" in d or "_error" in d)
                                                else f"{len(d)} keys")
        print(f"  -> {n}", file=sys.stderr)

    path = Path(args.output or f"cloud-history-{time.strftime('%Y%m%d-%H%M%S')}.json").resolve()
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    print(f"saved raw answers to {path}")

    # summary: newest missions first
    hist = out.get("missionhistory_all")
    if not isinstance(hist, list) or not hist:
        hist = out.get("missionhistory") if isinstance(out.get("missionhistory"), list) else []
    if hist:
        print(f"\n== missions ({len(hist)}) ==")
        keys = sorted({k for m in hist if isinstance(m, dict) for k in m})
        print("fields: " + ", ".join(keys))
        for m in hist[: args.show]:
            if not isinstance(m, dict):
                continue
            t = m.get("startTime") or m.get("start")
            when = time.strftime("%m-%d %H:%M", time.localtime(t)) if isinstance(t, (int, float)) else t
            extra = {k: v for k, v in m.items()
                     if HISTORY_KEYWORDS.search(k) and v not in (None, 0, "", [], {})}
            print(f"- {when} done={m.get('done')} dur={m.get('durationM')}m {fmt(extra)[:400]}")

    print("\n== fields that look pad / pump / error related (all answers) ==")
    seen = {}
    for p, v in _walk({k: v for k, v in out.items() if k != "robot"}):
        leaf = re.sub(r"\[\d+\]", "[]", p)
        if HISTORY_KEYWORDS.search(leaf.split(".")[-1]) or HISTORY_KEYWORDS.search(str(v)) and isinstance(v, str):
            seen.setdefault(leaf, set()).add(fmt(v)[:60])
    for leaf in sorted(seen):
        vals = sorted(seen[leaf])
        print(f"{leaf}: {', '.join(vals[:8])}{' ...' if len(vals) > 8 else ''}")
    if not seen:
        print("(none)")


# --------------------------------------------------------------------------
# mqtt


def make_client(blid: str, password: str):
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        sys.exit("paho-mqtt is not installed: pip install paho-mqtt")
    kwargs = dict(client_id=blid, clean_session=True, protocol=mqtt.MQTTv311)
    if hasattr(mqtt, "CallbackAPIVersion"):
        import warnings
        warnings.filterwarnings("ignore", category=DeprecationWarning)
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, **kwargs)
    else:
        client = mqtt.Client(**kwargs)
    client.username_pw_set(blid, password)
    client.tls_set_context(tls_context())
    client.tls_insecure_set(True)
    return client


def run_mqtt(args, on_payload, on_tick=None) -> None:
    """Connect, subscribe to everything, call on_payload(ts, topic, raw).

    on_tick(client) is called every 0.2s from the main thread; return True
    from it to stop."""
    ip, blid, pw = resolve(args)
    client = make_client(blid, pw)
    stop = {"flag": False}

    def on_connect(c, userdata, flags, rc):
        if rc != 0:
            msg = {4: "bad blid/password", 5: "not authorised"}.get(rc, "")
            print(f"connect failed rc={rc} {msg}", file=sys.stderr)
            if rc in (4, 5):
                stop["flag"] = True
            return
        print(f"connected to {ip}", file=sys.stderr)
        c.subscribe("#", qos=0)

    def on_disconnect(c, userdata, rc):
        if rc != 0:
            print(f"disconnected rc={rc}, reconnecting...", file=sys.stderr)

    def on_message(c, userdata, m):
        on_payload(time.time(), m.topic, bytes(m.payload))

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.reconnect_delay_set(1, 30)

    def _sig(*_):
        stop["flag"] = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    client.connect_async(ip, args.port, keepalive=60)
    client.loop_start()
    end = time.time() + args.duration if getattr(args, "duration", 0) else None
    try:
        while not stop["flag"] and (end is None or time.time() < end):
            time.sleep(0.2)
            if on_tick and on_tick(client):
                break
    finally:
        client.disconnect()
        client.loop_stop()


def decode(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def fmt(v) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


# --------------------------------------------------------------------------
# watch


def cmd_watch(args) -> None:
    state: dict = {}
    last: dict = {}
    fields = MOP_FIELDS + (args.field or [])

    def handle(ts, topic, raw):
        rep = reported_of(decode(raw))
        if rep is None:
            if args.all:
                print(f"{datetime.fromtimestamp(ts):%H:%M:%S} [{topic}] {raw[:300]!r}")
            return
        deep_merge(state, rep)
        if "lastCommand" in rep:
            remember_start(state)
        stamp = datetime.fromtimestamp(ts).strftime("%H:%M:%S.%f")[:-3]
        if args.all:
            print(f"{stamp} {fmt(rep)}")
        for f in fields:
            v = get_path(state, f)
            if v is None:
                continue
            if f not in last or last[f] != v:
                print(f"{stamp} {f} = {fmt(v)}" + ("" if f not in last else f"   (was {fmt(last[f])})"))
                last[f] = v
        if "pose" in rep and args.pose:
            print(f"{stamp} pose = {fmt(rep['pose'])}")
        sys.stdout.flush()

    run_mqtt(args, handle)


# --------------------------------------------------------------------------
# commands (the only part that writes to the robot)


def find_last_start(path: Path) -> dict:
    """The last app-started job (with map and rooms) found in a recording."""
    found = {}
    for rec in load_recording(path):
        lc = (reported_of(rec.get("json")) or {}).get("lastCommand")
        if isinstance(lc, dict) and lc.get("command") == "start" and lc.get("pmap_id"):
            found = lc
    return found


def remember_start(state: dict) -> None:
    """Keep the app's last job (map + rooms) so `send start` can reuse it."""
    lc = state.get("lastCommand")
    if isinstance(lc, dict) and lc.get("command") == "start" and lc.get("pmap_id"):
        cfg = load_config()
        if cfg.get("last_start") != lc:
            cfg["last_start"] = lc
            save_config(cfg)


def cmd_send(args) -> None:
    """Start a mop-only (or other mode) clean, or pause/resume/dock.

    For `start`, the map id and room id are taken from the robot's own
    lastCommand (the last job the app started), so only the mode and
    wetness change. Then it keeps printing mop fields like `watch`, and
    optionally records to a file, until Ctrl+C.
    """
    state: dict = {}
    sent = {"done": False, "t": time.time()}
    fh = open(args.out, "a", encoding="utf-8") if args.out else None
    last: dict = {}

    def build():
        if args.action != "start":
            cmd = {"command": args.action, "time": int(time.time()), "initiator": "localApp"}
            if args.action == "spot" and args.mode is not None:
                # unverified: same keys the app puts in a region's params,
                # sent at the top level as roombapy does for extra params
                cmd["operatingMode"] = args.mode
                cmd["padWetness"] = {"disposable": args.wetness, "reusable": args.wetness}
            return cmd
        lc = state.get("lastCommand") or {}
        if not lc.get("pmap_id"):
            lc = find_last_start(Path(args.from_log)) if args.from_log else load_config().get("last_start") or {}
        pmap = args.pmap_id or lc.get("pmap_id")
        pmapv = args.pmapv_id or lc.get("user_pmapv_id")
        regions = lc.get("regions") if isinstance(lc.get("regions"), list) else None
        if args.region:
            regions = [{"region_id": r, "type": "rid"} for r in args.region]
        if not pmap or not regions:
            sys.exit("no map/room info. Start a job once from the app (so lastCommand has pmap_id and"
                     " regions), or pass --pmap-id/--pmapv-id/--region.")
        new_regions = []
        for r in regions:
            params = dict(r.get("params") or {})
            params["operatingMode"] = 4 if args.mode is None else args.mode
            params["padWetness"] = {"disposable": args.wetness, "reusable": args.wetness}
            new_regions.append({"region_id": r.get("region_id"), "type": r.get("type", "rid"), "params": params})
        return {"command": "start", "time": int(time.time()), "initiator": "localApp", "ordered": 1,
                "pmap_id": pmap, "regions": new_regions, "user_pmapv_id": pmapv}

    def handle(ts, topic, raw):
        obj = decode(raw)
        if fh:
            rec = {"ts": round(ts, 3), "topic": topic}
            rec["json" if obj is not None else "raw"] = obj if obj is not None else raw.decode("latin-1")
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
        rep = reported_of(obj)
        if rep is None:
            return
        deep_merge(state, rep)
        if not sent["done"]:
            return
        stamp = datetime.fromtimestamp(ts).strftime("%H:%M:%S.%f")[:-3]
        for f in MOP_FIELDS:
            v = get_path(state, f)
            if v is not None and (f not in last or last[f] != v):
                print(f"{stamp} {f} = {fmt(v)}", flush=True)
                last[f] = v

    def tick(client):
        if sent.get("verdict"):
            return False
        if sent["done"]:
            # did the robot take it? lastCommand echoes accepted commands
            lc = state.get("lastCommand") or {}
            info = sent.get("info")
            if info is not None and info.is_published() and not sent.get("acked"):
                sent["acked"] = True
                print("written to the connection", file=sys.stderr)
            if lc.get("time") == sent["cmd"]["time"] and lc.get("command") == sent["cmd"]["command"]:
                sent["verdict"] = "ok"
                print(f"robot accepted: lastCommand = {fmt(lc)}", file=sys.stderr)
            elif time.time() - sent["at"] > 15:
                sent["verdict"] = "ignored"
                print("robot did NOT echo the command in lastCommand within 15s (ignored or not delivered).\n"
                      f"  ack={'yes' if sent.get('acked') else 'no'}  current lastCommand = {fmt(lc)}\n"
                      "  Is another watch/record running? Only one local connection works at a time.",
                      file=sys.stderr)
            return False
        # wait until connected AND the robot has sent its state, so we know
        # this connection is the live one
        if not client.is_connected() or "cleanMissionStatus" not in state:
            if time.time() - sent["t"] > 20 and not sent.get("warned"):
                sent["warned"] = True
                print("no state from robot yet (another client connected?). still waiting...", file=sys.stderr)
            return False
        if args.action == "start" and "lastCommand" not in state and time.time() - sent["t"] < 15:
            return False
        cmd = build()
        print("sending: " + fmt(cmd), file=sys.stderr)
        if not args.yes:
            if input("send this to the robot? [y/N] ").strip().lower() != "y":
                print("cancelled", file=sys.stderr)
                return True
        cmd["time"] = int(time.time())
        sent.update(done=True, cmd=cmd, at=time.time(),
                    info=client.publish("cmd", json.dumps(cmd), qos=0))  # roombapy/dorita980 use QoS 0
        print("sent. watching (Ctrl+C to stop; the robot keeps cleaning)", file=sys.stderr)
        return False

    try:
        run_mqtt(args, handle, tick)
    finally:
        if fh:
            fh.close()


# --------------------------------------------------------------------------
# record


def cmd_record(args) -> None:
    resolve(args)  # fail early before creating a file
    out = Path(args.out or f"roomba-{datetime.now():%Y%m%d-%H%M%S}.jsonl")
    out.parent.mkdir(parents=True, exist_ok=True)
    n = {"msgs": 0}
    fh = out.open("a", encoding="utf-8")
    print(f"recording to {out} (Ctrl+C to stop)", file=sys.stderr)
    state: dict = {}

    def handle(ts, topic, raw):
        obj = decode(raw)
        rec = {"ts": round(ts, 3), "topic": topic}
        if obj is not None:
            rec["json"] = obj
        else:
            rec["raw"] = raw.decode("latin-1")
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        fh.flush()
        n["msgs"] += 1
        rep = reported_of(obj)
        if rep:
            deep_merge(state, rep)
            if "lastCommand" in rep:
                remember_start(state)
        if not args.quiet:
            phase = get_path(state, "cleanMissionStatus.phase")
            print(f"\r{n['msgs']} msgs  phase={phase}  pad={state.get('detectedPad')}  "
                  f"wet={fmt(state.get('padWetness'))}  tank={state.get('tankLvl')}   ",
                  end="", file=sys.stderr)

    try:
        run_mqtt(args, handle)
    finally:
        fh.close()
        print(f"\nsaved {n['msgs']} messages to {out}", file=sys.stderr)


# --------------------------------------------------------------------------
# report


def load_recording(path: Path):
    for line in path.open(encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except ValueError:
            continue


def analyse(path: Path) -> dict:
    state: dict = {}
    changes = []  # (ts, field, old, new)
    poses = []  # (ts, x, y, theta, phase, opmode)
    last: dict = {}
    first_ts = last_ts = None
    seen_keys: set[str] = set()
    other_topics: dict[str, int] = {}
    for rec in load_recording(path):
        ts = rec.get("ts")
        first_ts = ts if first_ts is None else first_ts
        last_ts = ts
        rep = reported_of(rec.get("json"))
        if rep is None:
            other_topics[rec.get("topic", "?")] = other_topics.get(rec.get("topic", "?"), 0) + 1
            continue
        seen_keys.update(rep.keys())
        deep_merge(state, rep)
        for f in MOP_FIELDS:
            v = get_path(state, f)
            if v is None:
                continue
            if f not in last or last[f] != v:
                changes.append((ts, f, last.get(f), v))
                last[f] = v
        pose = rep.get("pose")
        if isinstance(pose, dict) and isinstance(pose.get("point"), dict):
            p = pose["point"]
            poses.append((ts, p.get("x"), p.get("y"), pose.get("theta"),
                          get_path(state, "cleanMissionStatus.phase"),
                          get_path(state, "cleanMissionStatus.operatingMode")))
    return {"state": state, "changes": changes, "poses": poses, "first": first_ts,
            "last": last_ts, "keys": sorted(seen_keys), "other_topics": other_topics}


# Codes that explain why a Combo might not lower / use its mop. Wording is
# based on the iRobot Classic app's own strings (as extracted by the
# roombapy-prime project, vendor_errors_classic.json), translated.
NOT_READY_MOP = {
    31: "タンクの水が少ない（満タンにしてから開始してください）",
    32: "フタが開いている",
    34: "パッドを認識できない",
    35: "パッドを認識できない",
    72: "タンクの水漏れ検知",
    73: "水位センサー異常 (Error 1015)",
    74: "水位センサー異常 (Error 1014)",
    271: "カーペット検知の異常 → カーペットを拭かないよう吸引のみに切替わることがある（再起動でリセット）",
}
ERROR_MOP = {
    35: "パッド未装着で水拭き不可",
    37: "タンクの水が少なくなった（給水して再開）",
    45: "フタが開いている",
    52: "パッドが汚れすぎて続行不可",
    73: "パッドの種類が変わった",
    1007: "モップアームの不具合 (Error 1007)",
    1008: "モップアームが引っかかって動かない (Error 1008)",
    1011: "カーペット検知の異常 → 吸引のみに切替わることがある (Error 1011)",
    1013: "タンクの水漏れ検知 (Error 1013)",
    1014: "水位センサー異常 (Error 1014)",
    1015: "水位センサー異常 (Error 1015)",
}


def _mop_bit(m) -> bool | None:
    return bool(m & 4) if isinstance(m, int) else None


def diagnose_lift(path: Path) -> list[tuple[str, str, str]]:
    """Look for reasons the mop was not lowered: refusal/error codes, the
    command the app sent (per room), and mode changes during the run."""
    state: dict = {}
    codes: dict[tuple[str, int], float] = {}
    op_changes = []  # (ts, old, new) during run
    prev_op = None
    floor_keys: dict[str, object] = {}
    for rec in load_recording(path):
        rep = reported_of(rec.get("json"))
        if rep is None:
            continue
        deep_merge(state, rep)
        ts = rec.get("ts")
        cms = state.get("cleanMissionStatus") or {}
        for kind in ("error", "notReady"):
            c = cms.get(kind)
            if isinstance(c, int) and c and (kind, c) not in codes:
                codes[(kind, c)] = ts
        for k in rep:
            if any(w in k.lower() for w in ("carpet", "floor", "arm", "lift")):
                floor_keys[k] = rep[k]
        if cms.get("phase") == "run":
            op = cms.get("operatingMode")
            if prev_op is not None and op != prev_op:
                op_changes.append((ts, prev_op, op))
            prev_op = op
    out = []
    t = lambda ts: datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "-"

    # 1. refusal / error codes
    hit = False
    for (kind, c), ts in sorted(codes.items(), key=lambda x: x[1] or 0):
        table = NOT_READY_MOP if kind == "notReady" else ERROR_MOP
        if c in table:
            out.append(("NG", f"{kind}={c} ({t(ts)})", table[c]))
            hit = True
        else:
            out.append(("??", f"{kind}={c} ({t(ts)})", "水拭きと直接関係ないコード（README参照）"))
    if not codes:
        out.append(("OK", "エラー / 開始拒否コード", "記録中は出ていません"))

    # 2. what the app actually asked for
    lc = state.get("lastCommand")
    if isinstance(lc, dict):
        top_op = lc.get("operatingMode")
        top_wet = lc.get("padWetness")
        if top_op is not None:
            mop = _mop_bit(top_op)
            out.append(("OK" if mop else "NG", "lastCommand.operatingMode（アプリの指令）",
                        f"{top_op}" + ("" if mop else " → 指令の時点で水拭きが含まれていない")))
        regions = lc.get("regions") if isinstance(lc.get("regions"), list) else []
        for r in regions:
            if not isinstance(r, dict):
                continue
            params = r.get("params") if isinstance(r.get("params"), dict) else {}
            rid = r.get("region_id") or r.get("id") or "?"
            rop = params.get("operatingMode", top_op)
            rwet = params.get("padWetness", top_wet)
            bad = (_mop_bit(rop) is False)
            out.append(("NG" if bad else "OK", f"部屋 {rid} の指令",
                        f"operatingMode={rop} padWetness={fmt(rwet)}"
                        + (" → この部屋は吸引のみの指令" if bad else "")))
        if top_op is None and not regions:
            out.append(("??", "lastCommand", fmt(lc)[:300]))
    else:
        out.append(("??", "lastCommand", "届いていません（掃除開始前から記録すると取れます）"))

    # 3. mode flips during the run
    for ts, old, new in op_changes:
        lost = _mop_bit(old) and _mop_bit(new) is False
        out.append(("NG" if lost else "OK", f"掃除中のモード変化 ({t(ts)})",
                    f"{old} → {new}" + (" → 途中で水拭きをやめた" if lost else "")))

    for k, v in floor_keys.items():
        out.append(("??", f"関連しそうなキー {k}", fmt(v)[:300]))

    if not hit and not any(s == "NG" for s, *_ in out):
        out.append(("??", "まとめ", "生データ上は理由が見当たりません。マップ上のカーペット領域"
                    "（アプリの地図編集）や部屋ごとの『吸引のみ』設定はクラウド側にあり、"
                    "ローカルMQTTには出ないことがあります。"))
    return out


def _dict_diff(old, new) -> str:
    if isinstance(old, dict) and isinstance(new, dict):
        parts = [f"{k}: {fmt(old.get(k))}→{fmt(new.get(k))}" for k in sorted(set(old) | set(new))
                 if old.get(k) != new.get(k)]
        return ", ".join(parts) or "(同じ)"
    return f"{fmt(old)} → {fmt(new)}"


def pushed_codes(old: list, new: list) -> list:
    """Codes newly pushed into the bbpause ring buffer.

    Observed on a Combo j9+ (stingray 24.29.5): newest entry FIRST, the
    oldest falls off the end. The smallest shift k with new[k:] equal to
    the head of old means new[:k] were added."""
    for k in range(1, len(new) + 1):
        if new[k:] == old[:len(new) - k]:
            return new[:k]
    return new


def diagnose_blackbox(path: Path) -> list[tuple[str, str, str]]:
    """Changes of the robot's black-box counters during the recording.

    The robot only sends these in its full-state bursts (on connect and
    every minute or so), so the time shown is when the change was first
    SEEN, not when it happened."""
    first: dict = {}
    last: dict = {}
    events = []
    for rec in load_recording(path):
        rep = reported_of(rec.get("json"))
        if rep is None:
            continue
        for k in BLACKBOX_FIELDS:
            if k not in rep:
                continue
            v = rep[k]
            if k not in first:
                first[k] = v
            elif last.get(k) != v:
                events.append((rec.get("ts"), k, last.get(k), v))
            last[k] = v
    out = []
    t = lambda ts: datetime.fromtimestamp(ts).strftime("%H:%M:%S.%f")[:-3] if ts else "-"
    if "bbpause" in first:
        p0 = (first["bbpause"] or {}).get("pauses") or []
        p1 = (last["bbpause"] or {}).get("pauses") or []
        n0, n1 = p0.count(1008), p1.count(1008)
        out.append(("NG" if 1008 in p1 else "OK", "bbpause.pauses（直近10回の一時停止理由・新しい順）",
                    f"開始時 {p0} → 終了時 {p1}。1008(モップアーム停止) {n0}件→{n1}件"))
        for ts, k, o, n in events:
            if k == "bbpause":
                old = (o or {}).get("pauses") or []
                new = (n or {}).get("pauses") or []
                added = pushed_codes(old, new)
                out.append(("NG" if 1008 in added else "??", f"bbpause 変化を受信 {t(ts)}",
                            f"新しく記録: {added}" + (" ← 1008 モップアーム停止" if 1008 in added else "")))
    else:
        out.append(("??", "bbpause", "届いていません（記録時間が短すぎる可能性）"))
    for ts, k, o, n in events:
        if k != "bbpause":
            out.append(("??", f"{k} 変化を受信 {t(ts)}", _dict_diff(o, n)))
    return out


def diagnose_mop(path: Path) -> list[tuple[str, str, str]]:
    """Check whether mopping was really happening. Returns (status, item, detail).

    status is OK / NG / ?? . The main physical evidence is the water tank:
    if the robot claims to be mopping but tankLvl never drops, no water left
    the tank.
    """
    state: dict = {}
    run_samples = []  # (ts, opmode, tankLvl, detectedPad, padWetness)
    for rec in load_recording(path):
        rep = reported_of(rec.get("json"))
        if rep is None:
            continue
        deep_merge(state, rep)
        if get_path(state, "cleanMissionStatus.phase") == "run":
            run_samples.append((rec.get("ts"),
                                get_path(state, "cleanMissionStatus.operatingMode"),
                                state.get("tankLvl"), state.get("detectedPad"),
                                state.get("padWetness")))
    out = []
    if not run_samples:
        return [("??", "掃除中(phase=run)の記録", "なし。掃除の開始前から記録してください。")]
    dur = (run_samples[-1][0] - run_samples[0][0]) / 60
    out.append(("OK", "掃除中の記録", f"{len(run_samples)}件 / 約{dur:.1f}分"))

    modes = sorted({m for _, m, *_ in run_samples if isinstance(m, int)})
    if not modes:
        out.append(("??", "operatingMode", "届いていません（このファームでは未対応の可能性）"))
    else:
        # time spent per mode during run (each sample holds until the next one)
        secs: dict = {}
        for (t0, m, *_), (t1, *_r) in zip(run_samples, run_samples[1:]):
            secs[m] = secs.get(m, 0) + (t1 - t0)
        total = sum(v for k, v in secs.items() if isinstance(k, int) and k & 6) or 1
        mop_s = sum(v for k, v in secs.items() if isinstance(k, int) and k & 4)
        share = mop_s / total * 100
        names = {0: "なし", 1: "移動", 2: "吸引", 4: "水拭き", 6: "吸引+水拭き"}
        detail = " / ".join(f"{k}({names.get(k, '?')}) {v / 60:.1f}分" for k, v in sorted(secs.items(), key=lambda x: str(x[0])))
        status = "OK" if share >= 50 else "NG"
        out.append((status, "operatingMode（4のビット=水拭き）の時間",
                    f"{detail} → 清掃時間のうち水拭き {share:.0f}%"
                    + ("" if status == "OK" else " → ロボット自身はほとんど水拭きしていないと言っている")))

    pads = sorted({str(p) for *_, p, _ in run_samples if p is not None})
    if pads:
        bad = [p for p in pads if p in ("invalid", "noPad", "padPlate")]
        out.append(("NG" if bad else "OK", "detectedPad（パッド検知）", ", ".join(pads)
                    + (" → パッドを認識していない時間あり" if bad else "")))
    else:
        out.append(("??", "detectedPad", "届いていません"))

    wets = sorted({fmt(w) for *_, w in run_samples if w is not None})
    out.append(("OK" if wets else "??", "padWetness（水量設定）", ", ".join(wets) or "届いていません"))

    tanks = [t for _, _, t, _, _ in run_samples if isinstance(t, (int, float))]
    if len(tanks) >= 2:
        drop = tanks[0] - tanks[-1]
        lo, hi = min(tanks), max(tanks)
        if drop > 0:
            out.append(("OK", "tankLvl（タンク残量）の減少",
                        f"{tanks[0]} → {tanks[-1]}（{drop}減少, 最小{lo} 最大{hi}）"))
        else:
            out.append(("NG", "tankLvl（タンク残量）の減少",
                        f"{tanks[0]} → {tanks[-1]}（減っていない）→ 水が出ていない可能性が高い"))
    else:
        out.append(("??", "tankLvl", "掃除中の値が足りません"))

    mr = state.get("mopReady")
    if isinstance(mr, dict):
        flags = [k for k, v in mr.items() if (k in ("tankPresent", "lidClosed") and v is False)
                 or (k not in ("tankPresent", "lidClosed") and v is True)]
        out.append(("NG" if flags else "OK", "mopReady", fmt(mr)))
    return out


def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


PHASE_COLORS = {"run": "#2563eb", "hmMidMsn": "#f59e0b", "hmPostMsn": "#6b7280",
                "evac": "#9333ea", "stuck": "#dc2626", "charge": "#16a34a",
                "pause": "#a3a3a3", "hmUsrDock": "#6b7280"}


def pose_svg(poses) -> str:
    pts = [(x, y, ph) for _, x, y, _, ph, _ in poses if isinstance(x, (int, float)) and isinstance(y, (int, float))]
    if len(pts) < 2:
        return "<p>位置(pose)データなし。このファームウェアはposeを送っていない可能性があります。</p>"
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    span = max(maxx - minx, maxy - miny, 1)
    size, pad = 600, 20
    sc = (size - 2 * pad) / span

    def tr(x, y):
        return pad + (x - minx) * sc, size - pad - (y - miny) * sc

    segs = []
    for (x1, y1, ph), (x2, y2, _) in zip(pts, pts[1:]):
        a, b = tr(x1, y1)
        c, d = tr(x2, y2)
        col = PHASE_COLORS.get(ph, "#111")
        segs.append(f'<line x1="{a:.1f}" y1="{b:.1f}" x2="{c:.1f}" y2="{d:.1f}" stroke="{col}" stroke-width="2" stroke-opacity="0.7"/>')
    sx, sy = tr(*pts[0][:2])
    legend = " ".join(f'<span style="color:{c}">■ {_esc(k)}</span>' for k, c in PHASE_COLORS.items())
    return (f'<svg viewBox="0 0 {size} {size}" width="100%" style="max-width:{size}px;border:1px solid #ddd">'
            + "".join(segs)
            + f'<circle cx="{sx:.1f}" cy="{sy:.1f}" r="6" fill="#16a34a"/></svg>'
            + f"<p class=small>緑の丸=記録開始位置。線の色=phase。{legend}</p>"
            + f"<p class=small>範囲: x {minx}〜{maxx}, y {miny}〜{maxy}（単位はロボット内部座標、おおむねmm）</p>")


def cmd_report(args) -> None:
    path = Path(args.file)
    a = analyse(path)
    t = lambda ts: datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "-"
    st = a["state"]
    rows = "".join(
        f"<tr><td>{t(ts)}</td><td>{_esc(f)}</td><td>{_esc(fmt(o)) if o is not None else ''}</td>"
        f"<td><b>{_esc(fmt(n))}</b></td></tr>"
        for ts, f, o, n in a["changes"])
    summary = "".join(
        f"<tr><td>{_esc(f)}</td><td>{_esc(fmt(get_path(st, f)))}</td></tr>"
        for f in MOP_FIELDS if get_path(st, f) is not None)
    colors = {"OK": "#16a34a", "NG": "#dc2626", "??": "#a16207"}
    diag_rows = "".join(
        f'<tr><td style="color:{colors[s_]};font-weight:bold">{s_}</td><td>{_esc(i)}</td><td>{_esc(d)}</td></tr>'
        for s_, i, d in diagnose_mop(path))
    lift_rows = "".join(
        f'<tr><td style="color:{colors[s_]};font-weight:bold">{s_}</td><td>{_esc(i)}</td><td>{_esc(d)}</td></tr>'
        for s_, i, d in diagnose_lift(path))
    bb_rows = "".join(
        f'<tr><td style="color:{colors[s_]};font-weight:bold">{s_}</td><td>{_esc(i)}</td><td>{_esc(d)}</td></tr>'
        for s_, i, d in diagnose_blackbox(path))
    mop_keys = [k for k in a["keys"] if any(w in k.lower() for w in ("pad", "mop", "tank", "wet", "lid", "scrub", "rank", "water"))]
    html = f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Roomba raw report {path.name}</title>
<style>body{{font-family:sans-serif;margin:12px;line-height:1.4}}table{{border-collapse:collapse;font-size:13px}}
td,th{{border:1px solid #ddd;padding:3px 6px;vertical-align:top;word-break:break-all}}.small{{font-size:12px;color:#555}}
details{{margin:8px 0}}td:first-child{{white-space:nowrap}}</style></head><body>
<h1>Roomba 生データレポート</h1>
<p class=small>{_esc(path.name)} / {t(a['first'])} 〜 {t(a['last'])} /
pose {len(a['poses'])}点 / 変化 {len(a['changes'])}件</p>
<h2>水拭き診断</h2><table><tr><th>判定</th><th>項目</th><th>内容</th></tr>{diag_rows}</table>
<p class=small>tankLvl の分解能が粗い（満タン付近で変化しない）可能性もあるので、掃除前後にタンクの水量を目視・計量して照合するのが確実です。</p>
<h2>モップを下ろさなかった理由の手がかり</h2><table><tr><th>判定</th><th>項目</th><th>内容</th></tr>{lift_rows}</table>
<h2>本体ブラックボックスの変化</h2><table><tr><th>判定</th><th>項目</th><th>内容</th></tr>{bb_rows}</table>
<h2>水拭き関連っぽいキー（実際に届いたもの）</h2><p>{_esc(', '.join(mop_keys)) or 'なし'}</p>
<h2>最終状態（水拭き関連）</h2><table>{summary}</table>
<h2>変化タイムライン</h2><table><tr><th>時刻</th><th>フィールド</th><th>前</th><th>後</th></tr>{rows}</table>
<h2>走行軌跡</h2>{pose_svg(a['poses'])}
<details><summary>他のトピック</summary><pre>{_esc(json.dumps(a['other_topics'], indent=1, ensure_ascii=False))}</pre></details>
<details><summary>最終状態（全フィールド）</summary><pre>{_esc(json.dumps(st, indent=1, ensure_ascii=False))}</pre></details>
</body></html>"""
    out = Path(args.out or path.with_suffix(".html"))
    out.write_text(html, encoding="utf-8")
    print(f"wrote {out}")


def cmd_set(args) -> None:
    """Write one setting via the `delta` topic (same as roombapy's set_preference).

    A dotted key (featureFlags.padWetoutEnable) sends the WHOLE parent
    object with just that value changed, so the robot never sees a partial
    object that could wipe the other entries. Then waits to see whether the
    robot reports the new value."""
    try:
        value = json.loads(args.value)
    except ValueError:
        value = args.value
    state: dict = {}
    st = {"sent": None, "payload": None, "done": False, "t": time.time()}
    top, _, sub = args.key.partition(".")

    def handle(ts, topic, raw):
        rep = reported_of(decode(raw))
        if rep:
            deep_merge(state, rep)
            if st["sent"] and top in rep:
                st["fresh"] = True  # the robot re-sent this key after our write

    def tick(client):
        if st["done"]:
            return True
        if st["sent"] is None:
            if not client.is_connected() or top not in state:
                if time.time() - st["t"] > 25:
                    print(f"robot never reported '{top}', not sending", file=sys.stderr)
                    return True
                return False
            cur = get_path(state, args.key)
            if sub:
                obj = json.loads(json.dumps(state[top]))
                node = obj
                parts = sub.split(".")
                for part in parts[:-1]:
                    node = node.setdefault(part, {})
                node[parts[-1]] = value
                payload = {"state": {top: obj}}
            else:
                payload = {"state": {top: value}}
            print(f"current {args.key} = {fmt(cur)}", file=sys.stderr)
            print("sending on delta: " + fmt(payload), file=sys.stderr)
            if not args.yes and input("send? [y/N] ").strip().lower() != "y":
                print("cancelled", file=sys.stderr)
                return True
            client.publish("delta", json.dumps(payload), qos=0)
            st["sent"] = time.time()
            return False
        now = get_path(state, args.key)
        if now == value:
            print(f"robot now reports {args.key} = {fmt(now)}  (accepted)", file=sys.stderr)
            st["done"] = True
        elif st.get("fresh"):
            print(f"robot re-sent {top} and still reports {args.key} = {fmt(now)} (ignored / read-only)", file=sys.stderr)
            st["done"] = True
        elif time.time() - st["sent"] > 240:
            print(f"robot did not re-send {top} within 4 min; unknown. Check with `snapshot`.", file=sys.stderr)
            st["done"] = True
        return False

    args.duration = 0
    run_mqtt(args, handle, tick)


def cmd_snapshot(args) -> None:
    """Save the robot's full current state (one merged JSON) and exit."""
    state: dict = {}
    got = {"t": None}

    def handle(ts, topic, raw):
        rep = reported_of(decode(raw))
        if rep:
            deep_merge(state, rep)
            if len(rep) > 15:
                got["t"] = got["t"] or time.time()

    def tick(client):
        return got["t"] is not None and time.time() - got["t"] > 3

    if not getattr(args, "duration", 0):
        args.duration = 30
    run_mqtt(args, handle, tick)
    out = Path(args.out or f"snapshot-{datetime.now():%Y%m%d-%H%M%S}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"saved": datetime.now().isoformat(), "reported": state}, indent=1, ensure_ascii=False))
    print(f"saved {len(state)} keys to {out}")
    bp = (state.get("bbpause") or {}).get("pauses")
    if bp is not None:
        print(f"bbpause.pauses = {bp}  (1008 x{bp.count(1008)})")


def cmd_diag(args) -> None:
    print("== 水拭きできていたか ==")
    for status, item, detail in diagnose_mop(Path(args.file)):
        print(f"[{status}] {item}: {detail}")
    print("== モップを下ろさなかった理由の手がかり ==")
    for status, item, detail in diagnose_lift(Path(args.file)):
        print(f"[{status}] {item}: {detail}")
    print("== 本体ブラックボックスの変化 ==")
    for status, item, detail in diagnose_blackbox(Path(args.file)):
        print(f"[{status}] {item}: {detail}")


# --------------------------------------------------------------------------


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("discover", help="find robots on the LAN")
    d.add_argument("--ip", help="ask one IP instead of broadcasting")
    d.add_argument("--timeout", type=float, default=5)
    d.add_argument("--save", action="store_true", help="save the first robot even if several answer")
    d.set_defaults(func=cmd_discover)

    pw = sub.add_parser("password", help="get local password (hold HOME first)")
    pw.add_argument("--ip")
    pw.add_argument("--blid")
    pw.add_argument("--port", type=int, default=MQTT_PORT)
    pw.add_argument("-y", "--yes", action="store_true", help="don't wait for Enter")
    pw.set_defaults(func=cmd_password)

    cp = sub.add_parser("cloud-password", help="get blid/password via iRobot account login")
    cp.add_argument("--email")
    cp.add_argument("--blid", help="pick this robot if the account has several")
    cp.add_argument("--country", default="JP", help="country code for endpoint discovery (default JP)")
    cp.set_defaults(func=cmd_cloud_password)

    ch = sub.add_parser("cloud-history", help="read-only: mission history / parts from the iRobot cloud (raw JSON)")
    ch.add_argument("--email")
    ch.add_argument("--blid")
    ch.add_argument("--country", default="JP")
    ch.add_argument("--count", type=int, default=100, help="missions to ask for (default 100)")
    ch.add_argument("--show", type=int, default=20, help="missions to summarise (default 20)")
    ch.add_argument("-o", "--output", help="raw JSON file (default cloud-history-<time>.json)")
    ch.set_defaults(func=cmd_cloud_history)

    ce = sub.add_parser("cloud-events", help="offline: show timeline events (wetOut/error/pause) from a cloud-history file")
    ce.add_argument("file")
    ce.add_argument("--type", default="wetOut,error,pause", help="comma list of event types ('' = all)")
    ce.add_argument("--show", type=int, default=12, help="missions to show (default 12, newest first)")
    ce.add_argument("--width", type=int, default=600)
    ce.add_argument("--keys", action="store_true", help="also list every event type and its fields")
    ce.set_defaults(func=cmd_cloud_events)

    def conn(sp):
        sp.add_argument("--ip")
        sp.add_argument("--blid")
        sp.add_argument("--password")
        sp.add_argument("--port", type=int, default=MQTT_PORT)
        sp.add_argument("--duration", type=float, default=0, help="stop after N seconds (0 = until Ctrl+C)")

    w = sub.add_parser("watch", help="print mop-related fields as they change")
    conn(w)
    w.add_argument("--all", action="store_true", help="also print every raw message")
    w.add_argument("--pose", action="store_true", help="also print pose updates")
    w.add_argument("--field", action="append", help="extra dotted field to watch (repeatable)")
    w.set_defaults(func=cmd_watch)

    sd = sub.add_parser("send", help="send a command: start (mop only by default) / pause / resume / stop / dock")
    conn(sd)
    sd.add_argument("action", choices=["start", "spot", "wipe", "pause", "resume", "stop", "dock", "find"])
    sd.add_argument("--mode", type=int, default=None, help="operatingMode: 4=mop only (start default), 6=vac+mop, 2=vac only. With spot: experimental")
    sd.add_argument("--wetness", type=int, default=2, choices=[1, 2, 3], help="pad wetness 1-3 (default 2)")
    sd.add_argument("--region", action="append", help="room id (default: rooms of the app's last job)")
    sd.add_argument("--from-log", help="take map/rooms from the last app-started job in this recording")
    sd.add_argument("--pmap-id")
    sd.add_argument("--pmapv-id")
    sd.add_argument("-o", "--out", help="also record everything to this JSONL file")
    sd.add_argument("-y", "--yes", action="store_true", help="don't ask before sending")
    sd.set_defaults(func=cmd_send)

    r = sub.add_parser("record", help="record all MQTT messages to JSONL")
    conn(r)
    r.add_argument("-o", "--out")
    r.add_argument("-q", "--quiet", action="store_true")
    r.set_defaults(func=cmd_record)

    rp = sub.add_parser("report", help="make an HTML report from a recording")
    rp.add_argument("file")
    rp.add_argument("-o", "--out")
    rp.set_defaults(func=cmd_report)

    se = sub.add_parser("set", help="write one setting via delta (e.g. featureFlags.padWetoutEnable 0)")
    conn(se)
    se.add_argument("key", help="setting name, dotted for nested (featureFlags.padWetoutEnable)")
    se.add_argument("value", help="JSON value: 0, 1, true, \"text\" ...")
    se.add_argument("-y", "--yes", action="store_true")
    se.set_defaults(func=cmd_set)

    sn = sub.add_parser("snapshot", help="save the robot's full current state to a JSON file")
    conn(sn)
    sn.add_argument("-o", "--out")
    sn.set_defaults(func=cmd_snapshot)

    dg = sub.add_parser("diag", help="check if mopping really happened in a recording")
    dg.add_argument("file")
    dg.set_defaults(func=cmd_diag)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
