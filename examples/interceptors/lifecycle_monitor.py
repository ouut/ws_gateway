#!/usr/bin/env python3
"""
lifecycle_monitor.py — Monitor control-plane events from ws_gateway.

Receives lifecycle event notifications (user join/leave/kick, room destroy)
from the gateway's fire-and-forget lifecycle hook.

Event wire format (after the 4-byte length prefix):
  [1B event_type][1B room_len][room bytes][1B user_len][user bytes]

Event types:
  0x01 = UserJoined    "alice joined lobby"
  0x02 = UserLeft      "bob left lobby"
  0x03 = UserKicked    "old_alice kicked from lobby (duplicate connection)"
  0x04 = RoomDestroyed "lobby destroyed (last user left)"

Usage:
  # stdin/stdout mode (for --lifecycle-cmd)
  python3 lifecycle_monitor.py

  # TCP server mode (for --lifecycle-tcp 127.0.0.1:9000)
  python3 lifecycle_monitor.py --tcp 127.0.0.1:9000

  # Unix socket mode (for --lifecycle-socket /tmp/lifecycle.sock)
  python3 lifecycle_monitor.py --unix /tmp/lifecycle.sock

  # Pipe to a webhook or write to a log file
  python3 lifecycle_monitor.py --format json --output /tmp/lifecycle.jsonl

Gateway:
  ./gateway --lifecycle-socket /tmp/lifecycle.sock
  ./gateway --lifecycle-tcp 127.0.0.1:9000
  ./gateway --lifecycle-cmd "python3 examples/interceptors/lifecycle_monitor.py --format json"
"""

import argparse
import json
import os
import signal
import socket
import struct
import sys
import time
from typing import Optional

# ---- event types -----------------------------------------------------------

EVENT_USER_JOINED = 0x01
EVENT_USER_LEFT = 0x02
EVENT_USER_KICKED = 0x03
EVENT_ROOM_CREATED = 0x04
EVENT_ROOM_DESTROYED = 0x05

EVENT_NAMES = {
    EVENT_USER_JOINED: "user_joined",
    EVENT_USER_LEFT: "user_left",
    EVENT_USER_KICKED: "user_kicked",
    EVENT_ROOM_CREATED: "room_created",
    EVENT_ROOM_DESTROYED: "room_destroyed",
}

# Emoji for pretty text output
EVENT_ICONS = {
    EVENT_USER_JOINED: "🟢",
    EVENT_USER_LEFT: "🔴",
    EVENT_USER_KICKED: "👢",
    EVENT_ROOM_CREATED: "🏠",
    EVENT_ROOM_DESTROYED: "💥",
}


# ---- event decoder ---------------------------------------------------------

def decode_event(payload: bytes) -> dict:
    """Decode a lifecycle event payload → dict.

    Format: [1B event_type][1B room_len][room bytes][1B user_len][user bytes]
    """
    if len(payload) < 2:
        raise ValueError(f"payload too short: {len(payload)} bytes")

    event_type = payload[0]
    room_len = payload[1]

    if len(payload) < 2 + room_len + 1:
        raise ValueError(f"truncated payload: room_len={room_len}")

    room_id = payload[2:2 + room_len].decode("ascii")

    user_len = payload[2 + room_len]
    if user_len > 0:
        if len(payload) < 2 + room_len + 1 + user_len:
            raise ValueError("truncated payload: user field")
        user_id = payload[3 + room_len:3 + room_len + user_len].decode("ascii")
    else:
        user_id = None

    return {
        "event_type": event_type,
        "event_name": EVENT_NAMES.get(event_type, f"unknown(0x{event_type:02X})"),
        "room_id": room_id,
        "user_id": user_id,
    }


# ---- event handler ---------------------------------------------------------

class LifecycleHandler:
    """Process lifecycle events and output in the chosen format."""

    def __init__(self, args):
        self.format = args.format
        self.output_path = args.output
        self.output = open(args.output, "a") if args.output else sys.stderr
        self.count = 0

    def handle(self, event: dict):
        self.count += 1
        ts = time.time()
        name = event["event_name"]
        room = event["room_id"]
        user = event["user_id"] or "-"

        if self.format == "json":
            entry = json.dumps({
                "ts": ts,
                "seq": self.count,
                "event": name,
                "room_id": room,
                "user_id": user,
            })
            self.output.write(entry + "\n")

        elif self.format == "csv":
            self.output.write(f"{ts:.6f},{self.count},{name},{room},{user}\n")

        else:  # text
            icon = EVENT_ICONS.get(event["event_type"], "?")
            self.output.write(
                f"{icon} [{self.count:05d}] {name:16s} "
                f"room={room:8s} user={user:10s}\n"
            )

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
    """Read length-prefixed events from stdin."""
    handler = LifecycleHandler(args)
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
            handler.handle(event)
    finally:
        handler.close()


def handle_client_connection(conn, addr, args):
    """Handle one TCP/Unix client connection (multiple events may arrive)."""
    handler = LifecycleHandler(args)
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
            handler.handle(event)
    except Exception as e:
        print(f"[error] {addr}: {e}", file=sys.stderr)
    finally:
        handler.close()


def run_tcp_server(args):
    """Listen for TCP lifecycle events."""
    host, port = args.tcp.rsplit(":", 1)
    port = int(port)

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, port))
    server.listen(128)
    print(f"[listen] TCP {host}:{port}", file=sys.stderr)

    stop = False
    def _handler(sig, frame):
        nonlocal stop
        stop = True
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
            print(f"[disconnect] {addr}", file=sys.stderr)

    server.close()
    print("[shutdown] TCP server stopped", file=sys.stderr)


def run_unix_server(args):
    """Listen for Unix socket lifecycle events."""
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
        nonlocal stop
        stop = True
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
            print(f"[disconnect] unix client", file=sys.stderr)

    server.close()
    os.unlink(path)
    print("[shutdown] Unix server stopped", file=sys.stderr)


# ---- main ------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="ws_gateway lifecycle event monitor"
    )
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix socket server (path)")
    ap.add_argument("--format", choices=["text", "json", "csv"], default="text",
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
