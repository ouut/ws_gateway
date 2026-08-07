#!/usr/bin/env python3
"""
shared_auth.py — Bidirectional Auth + Packet Logging

Demonstrates MODE 1 (shared chain): the same processor handles both
pre_route (ingress) and post_route (egress), because auth rules and
logging apply regardless of packet direction.

This example:
  1. DROPS packets from unauthorized rooms/users (auth filter)
  2. LOGS all allowed packets with direction inferred from context
  3. PASSES through unmodified

Run modes:
  python3 shared_auth.py --allow-room ninja1 --tcp 127.0.0.1:9000
  python3 shared_auth.py --allow-room ninja1                 (stdin)

Gateway:
  ./gateway --intercept-tcp 127.0.0.1:9000

Multiple processors can be chained (config order = execution order):
  ./gateway \
    --intercept-cmd "python3 shared_auth.py --allow-room ninja1" \
    --intercept-cmd "python3 ../transform.py --compress"
"""

import argparse
import sys
import os
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from protocol import (
    PKT_NAMES, TGT_NAMES,
    decode_packet, read_packet, write_packet, write_drop, server_main,
)


class SharedAuthLogger:
    """Bidirectional: same logic for pre_route and post_route."""

    def __init__(self, args):
        self.allow_rooms = set(args.allow_room or [])
        self.count = 0

    def process(self, wire: bytes):
        """Process one packet. Return None to drop."""
        self.count += 1
        hdr, payload = decode_packet(wire)

        # ── Auth check ──────────────────────────────────────────────
        if self.allow_rooms and hdr["room_id"] not in self.allow_rooms:
            print(f"[DROP #{self.count}] {hdr['pkt_type_name']:12s} "
                  f"room={hdr['room_id']} user={hdr['user_id']} "
                  f"— room not in allowlist", file=sys.stderr)
            return None  # ← drop packet
        # ────────────────────────────────────────────────────────────

        # ── Log ─────────────────────────────────────────────────────
        tgt = "BROADCAST" if hdr["tgt_type"] == TGT_NAMES.get(0x01, "?") else "UNICAST"
        print(f"[ALLOW #{self.count}] {hdr['pkt_type_name']:12s} "
              f"room={hdr['room_id']:8s} user={hdr['user_id']:10s} "
              f"seq={hdr['seq']:5d} payload={len(payload):5d}B  {tgt}",
              file=sys.stderr)
        # ────────────────────────────────────────────────────────────

        # Pass through unmodified
        return wire


if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description="Bidirectional shared interceptor: auth + log"
    )
    ap.add_argument("--allow-room", action="append",
                    help="Only allow packets in this room (repeatable)")
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix socket server (path)")
    args = ap.parse_args()

    processor = SharedAuthLogger(args)
    server_main(args, processor.process)
