#!/usr/bin/env python3
"""
online_tracker.py — Track online users and rooms in real time.

Maintains an in-memory state of all rooms and users.  Prints a summary
whenever a lifecycle event changes the state.

Use case: dashboard showing "who's online", room occupancy monitoring,
alerting when a room is empty for too long.

Event wire format (from gateway lifecycle hook):
  [4B BE len][1B event_type][1B room_len][room][1B user_len][user]
  0x01=joined, 0x02=left, 0x03=kicked, 0x04=created, 0x05=destroyed

Usage:
  # stdin/stdout mode (for --lifecycle-cmd)
  python3 online_tracker.py

  # TCP server (for --lifecycle-tcp)
  python3 online_tracker.py --tcp 127.0.0.1:9000

  # Unix socket (for --lifecycle-socket)
  python3 online_tracker.py --unix /tmp/lifecycle.sock

  # Output as JSON state snapshots
  python3 online_tracker.py --format json --output /tmp/state.jsonl

Gateway:
  ./gateway --lifecycle-cmd "python3 examples/interceptors/online_tracker.py"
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

EVENT_USER_JOINED = 0x01
EVENT_USER_LEFT = 0x02
EVENT_USER_KICKED = 0x03
EVENT_ROOM_CREATED = 0x04
EVENT_ROOM_DESTROYED = 0x05

EVENT_NAMES = {
    0x01: "joined", 0x02: "left", 0x03: "kicked",
    0x04: "room_created", 0x05: "room_destroyed",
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
        "event_name": EVENT_NAMES.get(event_type, f"unknown({event_type})"),
        "room_id": room_id,
        "user_id": user_id,
    }


# ---- online tracker --------------------------------------------------------

class OnlineTracker:
    """Tracks room/user state: rooms[room_id] = set of user_ids."""

    def __init__(self, args):
        self.rooms: dict[str, set[str]] = defaultdict(set)
        self.format = args.format
        self.output_path = args.output
        self.output = open(args.output, "a") if args.output else sys.stderr
        self.event_count = 0

    def apply(self, event: dict):
        self.event_count += 1
        name = event["event_name"]
        room = event["room_id"]
        user = event["user_id"]

        if name == "room_created":
            self.rooms[room] = set()
        elif name == "room_destroyed":
            self.rooms.pop(room, None)
        elif name == "joined":
            self.rooms[room].add(user)
        elif name in ("left", "kicked"):
            if room in self.rooms:
                self.rooms[room].discard(user)

        self.print_state(event)

    def print_state(self, event: dict):
        name = event["event_name"]
        room = event["room_id"]
        user = event["user_id"] or "-"

        if self.format == "json":
            state = {
                "ts": time.time(),
                "seq": self.event_count,
                "event": name,
                "room": room,
                "user": user,
                "total_rooms": len(self.rooms),
                "total_users": sum(len(u) for u in self.rooms.values()),
                "rooms": {
                    r: sorted(list(u))
                    for r, u in self.rooms.items() if u
                },
            }
            self.output.write(json.dumps(state) + "\n")

        else:  # text
            total_users = sum(len(u) for u in self.rooms.values())
            icon = {"joined": "🟢", "left": "🔴", "kicked": "👢",
                    "room_created": "🏠", "room_destroyed": "💥"}.get(name, "?")
            self.output.write(
                f"{icon} [{self.event_count:05d}] {name:16s} "
                f"room={room:8s} user={user:10s} "
                f"| rooms={len(self.rooms)} users={total_users}\n"
            )
            # Show room occupancy for the affected room
            if room in self.rooms:
                members = ", ".join(sorted(self.rooms[room]))
                self.output.write(f"   [{room}] ({len(self.rooms[room])}): {members}\n")

        self.output.flush()

    def close(self):
        if self.output_path and self.output:
            self.output.close()


# ---- I/O helpers -----------------------------------------------------------

def read_exact(stream, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise EOFError(f"expected {n} bytes, got {len(buf)}")
        buf += chunk
    return buf


def run_stdin(args):
    tracker = OnlineTracker(args)
    try:
        while True:
            try:
                len_buf = read_exact(sys.stdin.buffer, 4)
            except EOFError:
                break
            total_len = struct.unpack("!I", len_buf)[0]
            if total_len == 0:
                continue
            payload = read_exact(sys.stdin.buffer, total_len)
            event = decode_event(payload)
            tracker.apply(event)
    finally:
        tracker.close()


def handle_client_connection(conn, addr, args):
    tracker = OnlineTracker(args)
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
            tracker.apply(event)
    except Exception as e:
        print(f"[error] {addr}: {e}", file=sys.stderr)
    finally:
        tracker.close()


def run_tcp_server(args):
    host, port = args.tcp.rsplit(":", 1)
    port = int(port)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, port))
    server.listen(128)
    print(f"[listen] TCP {host}:{port}", file=sys.stderr)
    stop = False
    def _handler(sig, frame):
        nonlocal stop; stop = True
    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)
    server.settimeout(1.0)
    while not stop:
        try:
            conn, addr = server.accept()
        except socket.timeout:
            continue
        print(f"[connect] {addr}", file=sys.stderr)
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            handle_client_connection(conn, addr, args)
        finally:
            conn.close()
    server.close()


def run_unix_server(args):
    path = args.unix
    try:
        os.unlink(path)
    except OSError:
        pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(128)
    print(f"[listen] Unix {path}", file=sys.stderr)
    stop = False
    def _handler(sig, frame):
        nonlocal stop; stop = True
    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)
    server.settimeout(1.0)
    while not stop:
        try:
            conn, _ = server.accept()
        except socket.timeout:
            continue
        print(f"[connect] unix client", file=sys.stderr)
        try:
            handle_client_connection(conn, "unix", args)
        finally:
            conn.close()
    server.close()
    os.unlink(path)


def main():
    ap = argparse.ArgumentParser(description="Online user/room tracker")
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix socket server (path)")
    ap.add_argument("--format", choices=["text", "json"], default="text",
                    help="Output format (default: text)")
    ap.add_argument("--output", help="Output file path (default: stderr)")
    args = ap.parse_args()

    if args.tcp:
        run_tcp_server(args)
    elif args.unix:
        run_unix_server(args)
    else:
        run_stdin(args)


if __name__ == "__main__":
    main()
