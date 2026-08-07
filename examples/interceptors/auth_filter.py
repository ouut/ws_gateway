#!/usr/bin/env python3
"""
auth_filter.py — Drop or allow packets based on room / user / type.

Use case: only allow whitelisted senders to route data into a room, or
block certain packet types from unauthorized users.

Configuration via CLI flags:
  --allow-room ROOM     only pass packets for this room (can repeat)
  --allow-user USER     only pass packets from this user (can repeat)
  --block-type TYPE     drop packets of this type (can repeat)
  --block-rooms FILE    load list of blocked rooms from file
  --invert              invert filter (drop allowed, pass blocked)

Usage:
  # Only allow room "ninja1"
  python3 auth_filter.py --allow-room ninja1

  # Block Heartbeat and AiEvent from "guest"
  python3 auth_filter.py --block-user guest --block-type Heartbeat --block-type AiEvent

  # Run as TCP server
  python3 auth_filter.py --allow-room lobby --tcp 0.0.0.0:9000

Gateway:
  ./gateway --intercept-cmd "python3 examples/interceptors/auth_filter.py --allow-room ninja1"
"""

import argparse
import sys

import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from protocol import (
    PKT_NAMES, TGT_NAMES,
    decode_packet, read_packet, write_packet, write_drop, server_main,
)


class AuthFilter:
    def __init__(self, args):
        self.allow_rooms = set(args.allow_room or [])
        self.allow_users = set(args.allow_user or [])
        self.block_users = set(args.block_user or [])
        self.block_types: set[int] = set()
        if args.block_type:
            for t in args.block_type:
                for k, v in PKT_NAMES.items():
                    if v.lower() == t.lower():
                        self.block_types.add(k)
                        break
                else:
                    # try as hex
                    try:
                        self.block_types.add(int(t, 16))
                    except ValueError:
                        print(f"[warn] unknown type: {t}", file=sys.stderr)
        self.invert = args.invert

    def check(self, hdr: dict) -> bool:
        """Return True to ALLOW the packet, False to DROP."""
        room = hdr["room_id"]
        user = hdr["user_id"]
        pkt_type = hdr["pkt_type"]

        allowed = True

        # whitelist check
        if self.allow_rooms and room not in self.allow_rooms:
            allowed = False
        if self.allow_users and user not in self.allow_users:
            allowed = False

        # blocklist check
        if user in self.block_users:
            allowed = False
        if pkt_type in self.block_types:
            allowed = False

        if self.invert:
            allowed = not allowed

        return allowed


def make_processor(args):
    filt = AuthFilter(args)

    def process(wire: bytes):
        hdr, payload = decode_packet(wire)
        if filt.check(hdr):
            print(f"[allow] {hdr['pkt_type_name']} {hdr['tgt_type_name']} "
                  f"room={hdr['room_id']} user={hdr['user_id']} "
                  f"seq={hdr['seq']} payload={len(payload)}B", file=sys.stderr)
            return wire
        else:
            print(f"[DROP]  {hdr['pkt_type_name']} {hdr['tgt_type_name']} "
                  f"room={hdr['room_id']} user={hdr['user_id']} "
                  f"seq={hdr['seq']}", file=sys.stderr)
            return None  # None → drop

    return process


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Auth filter interceptor")
    ap.add_argument("--allow-room", action="append", help="Allow this room (repeatable)")
    ap.add_argument("--allow-user", action="append", help="Allow this user (repeatable)")
    ap.add_argument("--block-user", action="append", help="Block this user (repeatable)")
    ap.add_argument("--block-type", action="append",
                    help="Block packet type: RawMotion/AiEvent/SystemCmd/Heartbeat (repeatable)")
    ap.add_argument("--invert", action="store_true", help="Invert filter logic")
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix socket server (path)")
    args = ap.parse_args()

    server_main(args, make_processor(args))
