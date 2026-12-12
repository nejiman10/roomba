#!/usr/bin/env python3
"""A tiny fake Roomba for testing roomba_raw.py without a robot.

Serves UDP discovery on 5678, the password request and a minimal MQTT 3.1.1
broker over TLS on the given port. After SUBSCRIBE it plays a short mopping
mission as shadow updates. Usage: fake_robot.py CERT KEY [PORT] [ok|carpet]
"""

import json
import socket
import ssl
import struct
import sys
import threading
import time

BLID = "0123456789ABCDEF"
PASSWORD = ":1:1700000000:FakePassword"


def udp_discovery(port=5678):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    while True:
        data, addr = s.recvfrom(1024)
        if data == b"irobotmcs":
            info = {"ver": "3", "hostname": f"Roomba-{BLID}", "robotname": "Fake j7",
                    "ip": "127.0.0.1", "mac": "00:00:00:00:00:01", "sw": "fake+24.29.6",
                    "sku": "c755840", "nc": 0, "proto": "mqtt", "cap": {"pose": 1}}
            s.sendto(json.dumps(info).encode(), addr)


def read_packet(conn):
    h = conn.recv(1)
    if not h:
        return None, None
    mult, length = 1, 0
    while True:
        b = conn.recv(1)[0]
        length += (b & 127) * mult
        mult *= 128
        if not b & 128:
            break
    body = b""
    while len(body) < length:
        body += conn.recv(length - len(body))
    return h[0], body


def read_packet_after(conn, h):
    mult, length = 1, 0
    while True:
        b = conn.recv(1)[0]
        length += (b & 127) * mult
        mult *= 128
        if not b & 128:
            break
    body = b""
    while len(body) < length:
        body += conn.recv(length - len(body))
    return h[0], body


def enc_len(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        out.append(b | (128 if n else 0))
        if not n:
            return bytes(out)


def publish(conn, topic, payload):
    t = topic.encode()
    body = struct.pack("!H", len(t)) + t + payload
    conn.sendall(bytes([0x30]) + enc_len(len(body)) + body)


def shadow(rep):
    return json.dumps({"state": {"reported": rep}}).encode()


SCENARIO = "ok"


def mission():
    if SCENARIO == "carpet":
        yield from mission_carpet()
        return
    yield {"featureFlags": {"padWetoutEnable": 1, "rugTraversal": 1},
           "detectedPad": "reusable", "padWetness": {"disposable": 2, "reusable": 2},
           "rankOverlap": 67, "tankLvl": 100, "lidOpen": False, "tankPresent": True,
           "mopReady": {"tankPresent": True, "lidClosed": True}, "batPct": 100,
           "cleanMissionStatus": {"cycle": "none", "phase": "charge", "mssnM": 0, "sqft": 0},
           "pose": {"theta": 0, "point": {"x": 0, "y": 0}}}
    yield {"cleanMissionStatus": {"cycle": "clean", "phase": "run", "operatingMode": 6},
           "lastCommand": {"command": "start", "initiator": "rmtApp", "padWetness": {"reusable": 2}}}
    for i in range(1, 30):
        yield {"pose": {"theta": i * 10, "point": {"x": (i % 6) * 300, "y": (i // 6) * 250}},
               "tankLvl": 100 - i * 2}
    yield {"cleanMissionStatus": {"phase": "hmPostMsn"}}


def mission_carpet():
    """App shows mopping, robot vacuums only because carpet detection failed."""
    yield {"detectedPad": "reusable", "padWetness": {"disposable": 2, "reusable": 2},
           "tankLvl": 100, "lidOpen": False, "tankPresent": True,
           "mopReady": {"tankPresent": True, "lidClosed": True},
           "cleanMissionStatus": {"cycle": "none", "phase": "charge", "notReady": 0, "error": 0}}
    yield {"cleanMissionStatus": {"cycle": "clean", "phase": "run", "operatingMode": 6},
           "lastCommand": {"command": "start", "initiator": "rmtApp", "operatingMode": 6,
                           "regions": [{"region_id": "3", "type": "rid", "params": {"operatingMode": 6, "padWetness": {"reusable": 2}}},
                                       {"region_id": "5", "type": "rid", "params": {"operatingMode": 2}}]}}
    yield {"cleanMissionStatus": {"error": 1011, "operatingMode": 2}}
    for i in range(1, 10):
        yield {"pose": {"theta": 0, "point": {"x": i * 100, "y": 0}}}
    yield {"cleanMissionStatus": {"phase": "hmPostMsn"}}


def handle(conn):
    try:
        first = conn.recv(1)
        if first == b"\xf0":
            conn.recv(6)
            pw = PASSWORD.encode() + b"\x00"
            msg = bytes.fromhex("f005efcc3b2900")[:7] + pw
            conn.sendall(bytes([0xF0, len(msg) - 2]) + msg[2:])
            return
        typ, body = read_packet_after(conn, first)
        # CONNECT: check credentials
        ok = BLID.encode() in body and PASSWORD.encode() in body
        conn.sendall(bytes([0x20, 2, 0, 0 if ok else 4]))
        if not ok:
            return
        while True:
            typ, body = read_packet(conn)
            if typ is None:
                return
            kind = typ >> 4
            if kind == 8:  # SUBSCRIBE
                pid = body[:2]
                conn.sendall(bytes([0x90, 3]) + pid + b"\x00")
                publish(conn, "wifistat", b'{"state":{"reported":{"signal":{"rssi":-50}}}}')
                for rep in mission():
                    publish(conn, f"$aws/things/{BLID}/shadow/update", shadow(rep))
                    time.sleep(0.02)
            elif kind == 3:  # PUBLISH from client (a command)
                tl = struct.unpack("!H", body[:2])[0]
                topic = body[2:2 + tl].decode()
                rest = body[2 + tl:]
                if (typ >> 1) & 3:
                    pid, rest = rest[:2], rest[2:]
                    conn.sendall(bytes([0x40, 2]) + pid)
                print(f"COMMAND on {topic}: {rest.decode()}", flush=True)
                cmd = json.loads(rest)
                if topic == "delta":
                    publish(conn, f"$aws/things/{BLID}/shadow/update", shadow(cmd["state"]))
                    continue
                mode = (cmd.get("regions") or [{}])[0].get("params", {}).get("operatingMode", 0)
                publish(conn, f"$aws/things/{BLID}/shadow/update",
                        shadow({"lastCommand": cmd, "cleanMissionStatus": {"phase": "run", "cycle": "clean", "operatingMode": mode}}))
            elif kind == 12:  # PINGREQ
                conn.sendall(bytes([0xD0, 0]))
            elif kind == 14:  # DISCONNECT
                return
    except (OSError, IndexError):
        pass
    finally:
        conn.close()


def main():
    cert, key = sys.argv[1], sys.argv[2]
    global SCENARIO
    port = int(sys.argv[3]) if len(sys.argv) > 3 else 8883
    SCENARIO = sys.argv[4] if len(sys.argv) > 4 else "ok"
    threading.Thread(target=udp_discovery, daemon=True).start()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen()
    print(f"fake robot on 127.0.0.1:{port}", flush=True)
    while True:
        c, _ = srv.accept()
        try:
            tc = ctx.wrap_socket(c, server_side=True)
        except ssl.SSLError:
            c.close()
            continue
        threading.Thread(target=handle, args=(tc,), daemon=True).start()


if __name__ == "__main__":
    main()
