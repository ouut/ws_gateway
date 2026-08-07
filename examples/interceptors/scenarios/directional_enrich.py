#!/usr/bin/env python3
"""
directional_enrich.py — Directional: pre_route validates, post_route enriches

Demonstrates MODE 2 (directional): pre_route and post_route use DIFFERENT
processors connected to different sockets/ports.

  pre_route:  validate packet format, reject malformed data (ingress guard)
  post_route: add per-user enrichment like AI predictions (egress tailoring)

Run two instances — one for pre, one for post:

  # Terminal 1: pre_route processor (auth/validation)
  python3 directional_enrich.py --mode pre --tcp 127.0.0.1:9001

  # Terminal 2: post_route processor (per-user enrichment)
  python3 directional_enrich.py --mode post --tcp 127.0.0.1:9002

  # Terminal 3: gateway
  ./gateway \
    --intercept-pre-tcp 127.0.0.1:9001 \
    --intercept-post-tcp 127.0.0.1:9002

Key insight:
  - pre_route runs ONCE per incoming packet
  - post_route runs ONCE PER DELIVERY TARGET (N times for broadcast)
  - The external processors DON'T need to know the direction —
    they just do their specific job on whatever socket they listen on.
"""

import argparse
import struct
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from protocol import (
    PKT_RAW_MOTION, PKT_AI_EVENT, PKT_NAMES,
    decode_packet, replace_payload,
    read_packet, write_packet, write_drop, server_main,
)


class PreRouteValidator:
    """
    pre_route: ingress guard.

    Checks every incoming packet BEFORE routing.  Drop invalid data
    at the door so it never reaches any client.
    """

    def __init__(self):
        self.count = 0

    def process(self, wire: bytes):
        self.count += 1
        hdr, payload = decode_packet(wire)

        # ── Validation examples ────────────────────────────────────
        # 1. RawMotion must be exactly 2652 bytes (per protocol spec)
        if hdr["pkt_type"] == PKT_RAW_MOTION:
            if len(payload) != 2652:
                print(f"[pre_route DROP #{self.count}] RawMotion "
                      f"wrong size: {len(payload)}B (expected 2652)",
                      file=sys.stderr)
                return None  # ← drop malformed motion data

        # 2. All packets must have a valid sequence number
        if hdr["seq"] == 0xFFFFFFFF:
            print(f"[pre_route DROP #{self.count}] invalid seq=MAX",
                      file=sys.stderr)
            return None
        # ────────────────────────────────────────────────────────────

        print(f"[pre_route ALLOW #{self.count}] {hdr['pkt_type_name']:12s} "
              f"room={hdr['room_id']} user={hdr['user_id']} "
              f"seq={hdr['seq']} payload={len(payload)}B",
              file=sys.stderr)
        return wire  # pass through to router


class PostRouteEnricher:
    """
    post_route: per-user egress tailoring.

    Called ONCE PER DELIVERY TARGET.  For broadcast, this is called N times.
    Each call can customize the packet for that specific recipient.
    """

    def __init__(self):
        self.count = 0

    def process(self, wire: bytes):
        self.count += 1
        hdr, payload = decode_packet(wire)
        user = hdr["user_id"]  # ← THIS IS THE TARGET USER in post_route!

        # ── Per-user enrichment examples ───────────────────────────
        # 1. Add per-user timestamp
        import time
        ts = struct.pack("!d", time.time())

        # 2. Add per-user sequence watermark
        marker = f"::delivered_to_{user}".encode()

        new_payload = payload + ts + marker
        # ────────────────────────────────────────────────────────────

        print(f"[post_route #{self.count}] {hdr['pkt_type_name']:12s} "
              f"→ user={user:10s} room={hdr['room_id']} "
              f"payload={len(payload)}→{len(new_payload)}B",
              file=sys.stderr)
        return replace_payload(wire, new_payload)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description="Directional interceptor: pre_route validator OR post_route enricher"
    )
    ap.add_argument("--mode", choices=["pre", "post"], required=True,
                    help="pre_route validator or post_route enricher")
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix socket server (path)")
    args = ap.parse_args()

    if args.mode == "pre":
        processor = PreRouteValidator()
        print("[mode] pre_route validator — checks incoming packets",
              file=sys.stderr)
    else:
        processor = PostRouteEnricher()
        print("[mode] post_route enricher — adds per-user data to outgoing packets",
              file=sys.stderr)

    server_main(args, processor.process)
