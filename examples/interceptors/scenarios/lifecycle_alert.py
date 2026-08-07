#!/usr/bin/env python3
"""
lifecycle_alert.py — Control-plane: Online Monitor + Alerting

Demonstrates MODE 3 (control-plane): fire-and-forget lifecycle events
that track room/user state and trigger alerts on anomalies.

Events received (one-way, no response needed):
  ROOM_CREATED   — first user joins empty room
  USER_JOINED    — user connects
  USER_LEFT      — user disconnects
  USER_KICKED    — duplicate (room,user) kicks old connection
  ROOM_DESTROYED — last user leaves

This example:
  1. Maintains in-memory room/user state
  2. Prints a dashboard on every event
  3. Alerts on: room exceeds capacity, user join/leave storm, idle rooms

Run modes:
  python3 lifecycle_alert.py                                    (stdin)
  python3 lifecycle_alert.py --tcp 127.0.0.1:9003
  python3 lifecycle_alert.py --unix /tmp/lifecycle.sock --alert-capacity 10

Gateway:
  ./gateway --lifecycle-cmd "python3 examples/interceptors/scenarios/lifecycle_alert.py"
  ./gateway --lifecycle-tcp 127.0.0.1:9003
"""

import argparse
import json
import os
import signal
import socket
import struct
import sys
import time
from collections import defaultdict
from typing import Optional

# ---- event types -----------------------------------------------------------

EVENT = {
    0x01: "USER_JOINED",
    0x02: "USER_LEFT",
    0x03: "USER_KICKED",
    0x04: "ROOM_CREATED",
    0x05: "ROOM_DESTROYED",
}

EVENT_ICON = {
    "USER_JOINED": "🟢",
    "USER_LEFT": "🔴",
    "USER_KICKED": "👢",
    "ROOM_CREATED": "🏠",
    "ROOM_DESTROYED": "💥",
}


# ---- event decoder ---------------------------------------------------------

def decode_event(payload: bytes) -> dict:
    if len(payload) < 2:
        raise ValueError("payload too short")
    event_type = payload[0]
    room_len = payload[1]
    room_id = payload[2:2 + room_len].decode("ascii")
    user_len = payload[2 + room_len]
    user_id = None
    if user_len > 0:
        user_id = payload[3 + room_len:3 + room_len + user_len].decode("ascii")
    return {
        "event_type": event_type,
        "event_name": EVENT.get(event_type, f"unknown({event_type})"),
        "room_id": room_id,
        "user_id": user_id,
    }


# ---- lifecycle alert handler -----------------------------------------------

class LifecycleAlerter:
    def __init__(self, args):
        self.rooms: dict[str, set[str]] = defaultdict(set)
        self.alert_capacity = args.alert_capacity or 0
        self.alert_storm = args.alert_storm or 0
        self.count = 0
        # Track recent events for storm detection
        self.recent_times: list[float] = []

    def apply(self, event: dict):
        self.count += 1
        name = event["event_name"]
        room = event["room_id"]
        user = event["user_id"]
        icon = EVENT_ICON.get(name, "?")

        # ── Update state ───────────────────────────────────────────
        if name == "ROOM_CREATED":
            self.rooms[room] = set()
        elif name == "ROOM_DESTROYED":
            self.rooms.pop(room, None)
        elif name == "USER_JOINED":
            self.rooms[room].add(user)
        elif name in ("USER_LEFT", "USER_KICKED"):
            if room in self.rooms:
                self.rooms[room].discard(user)
        # ────────────────────────────────────────────────────────────

        total_rooms = len(self.rooms)
        total_users = sum(len(u) for u in self.rooms.values())

        # ── Dashboard ───────────────────────────────────────────────
        print(f"\n{icon} [{self.count:05d}] {name:16s} "
              f"room={room:8s} user={user or '-':10s} "
              f"| rooms={total_rooms} users={total_users}",
              file=sys.stderr)

        # Show the affected room
        if room in self.rooms and self.rooms[room]:
            members = ", ".join(sorted(self.rooms[room]))
            print(f"   [{room}] ({len(self.rooms[room])}): {members}",
                  file=sys.stderr)
        elif name == "ROOM_DESTROYED":
            print(f"   [{room}] (empty — destroyed)", file=sys.stderr)

        # Show all rooms summary
        if self.rooms:
            print(f"   All rooms:", file=sys.stderr)
            for r, users in sorted(self.rooms.items()):
                print(f"     {r}: {len(users)} users", file=sys.stderr)
        # ────────────────────────────────────────────────────────────

        # ── Alerts ──────────────────────────────────────────────────
        # Alert 1: Room capacity exceeded
        if (self.alert_capacity > 0 and room in self.rooms
                and len(self.rooms[room]) > self.alert_capacity):
            print(f"\n⚠️  ALERT: room [{room}] at {len(self.rooms[room])} "
                  f"users (cap: {self.alert_capacity})!",
                  file=sys.stderr)

        # Alert 2: Join/leave storm detection
        now = time.time()
        self.recent_times.append(now)
        self.recent_times = [t for t in self.recent_times if now - t < 5.0]
        if self.alert_storm > 0 and len(self.recent_times) >= self.alert_storm:
            rate = len(self.recent_times) / 5.0
            print(f"\n⚠️  ALERT: event storm detected — "
                  f"{len(self.recent_times)} events in 5s "
                  f"({rate:.1f}/s)!",
                  file=sys.stderr)

        # Alert 3: Room created with suspicious name
        if name == "ROOM_CREATED" and len(room) == 1:
            print(f"\n⚠️  ALERT: suspicious room name: '{room}'",
                  file=sys.stderr)
        # ────────────────────────────────────────────────────────────

        sys.stderr.flush()


# ---- I/O helpers -----------------------------------------------------------

def read_exact(stream, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise EOFError(f"expected {n} bytes, got {len(buf)}")
        buf += chunk
    return buf


def handle_connection(conn, addr, alerter):
    try:
        stream = conn.makefile("rwb")
        while True:
            try:
                len_buf = read_exact(stream, 4)
            except EOFError:
                break
            total_len = struct.unpack("!I", len_buf)[0]
            if total_len == 0:
                continue
            payload = read_exact(stream, total_len)
            event = decode_event(payload)
            alerter.apply(event)
    except Exception as e:
        print(f"[error] {addr}: {e}", file=sys.stderr)


def run_stdin(args):
    alerter = LifecycleAlerter(args)
    stream = sys.stdin.buffer
    while True:
        try:
            len_buf = read_exact(stream, 4)
        except EOFError:
            break
        total_len = struct.unpack("!I", len_buf)[0]
        if total_len == 0:
            continue
        payload = read_exact(stream, total_len)
        event = decode_event(payload)
        alerter.apply(event)


def run_server(addr, args, mode="tcp"):
    alerter = LifecycleAlerter(args)
    if mode == "tcp":
        host, port = addr.rsplit(":", 1)
        port = int(port)
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((host, port))
    else:
        try:
            os.unlink(addr)
        except OSError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(addr)
    server.listen(128)

    print(f"[listen] {mode} {addr}", file=sys.stderr)
    stop = False
    def _handler(sig, frame):
        nonlocal stop; stop = True
    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)
    server.settimeout(1.0)

    while not stop:
        try:
            conn, client_addr = server.accept()
        except socket.timeout:
            continue
        print(f"[connect] {client_addr}", file=sys.stderr)
        try:
            if mode == "tcp":
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            handle_connection(conn, client_addr, alerter)
        finally:
            conn.close()
    server.close()
    if mode == "unix":
        os.unlink(addr)
    print("[shutdown]", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(
        description="Lifecycle event monitor with alerting"
    )
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix socket server (path)")
    ap.add_argument("--alert-capacity", type=int,
                    help="Alert when room exceeds this user count")
    ap.add_argument("--alert-storm", type=int,
                    help="Alert when event rate exceeds N events in 5 seconds")
    args = ap.parse_args()

    if args.tcp:
        run_server(args.tcp, args, "tcp")
    elif args.unix:
        run_server(args.unix, args, "unix")
    else:
        run_stdin(args)


if __name__ == "__main__":
    main()
