#!/usr/bin/env python3
"""
audit_log.py — Audit logging interceptor.

Use case: log every packet that passes through the gateway to a file or
console for auditing, debugging, or analytics.  Packets pass through
unchanged — this is a non-intrusive observer.

Output formats:
  --format json    NDJSON (one JSON object per line) — for log aggregators
  --format text    Human-readable one-liner — for tail -f
  --format csv     CSV with header — for spreadsheet analysis

Usage:
  # Log all packets to stderr (visible in gateway console)
  python3 audit_log.py

  # Log to file as JSON
  python3 audit_log.py --format json --output /var/log/gateway_audit.jsonl

  # Log only AiEvent packets
  python3 audit_log.py --type AiEvent

  # TCP server mode
  python3 audit_log.py --format json --tcp 0.0.0.0:9000

Gateway:
  ./gateway --intercept-cmd "python3 examples/interceptors/audit_log.py --format json --output /tmp/audit.jsonl"
"""

import argparse
import json
import sys
import time

import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from protocol import (
    PKT_NAMES, TGT_NAMES,
    decode_packet, read_packet, write_packet, server_main,
)


class AuditLogger:
    def __init__(self, args):
        self.filter_types: set[int] | None = None
        if args.type:
            self.filter_types = set()
            for t in args.type:
                for k, v in PKT_NAMES.items():
                    if v.lower() == t.lower():
                        self.filter_types.add(k)
                        break

        self.format = args.format
        self.output_path = args.output
        self.output = open(args.output, "a") if args.output else sys.stderr
        self.count = 0

        if self.format == "csv":
            self.output.write("ts,room_id,user_id,seq,pkt_type,tgt_type,payload_len\n")

    def log(self, hdr: dict, payload: bytes):
        """Write one log entry."""
        self.count += 1
        ts = time.time()
        room = hdr["room_id"]
        user = hdr["user_id"]
        seq = hdr["seq"]
        pkt = hdr["pkt_type_name"]
        tgt = hdr["tgt_type_name"]
        plen = hdr["payload_len"]

        if self.format == "json":
            entry = json.dumps({
                "ts": ts,
                "room_id": room,
                "user_id": user,
                "seq": seq,
                "pkt_type": pkt,
                "tgt_type": tgt,
                "payload_len": plen,
                "payload_hex": payload[:16].hex() if payload else "",
            })
            self.output.write(entry + "\n")

        elif self.format == "csv":
            self.output.write(f"{ts:.6f},{room},{user},{seq},{pkt},{tgt},{plen}\n")

        else:  # text
            preview = ""
            if payload:
                try:
                    preview = payload[:64].decode("utf-8", errors="replace")
                except Exception:
                    preview = payload[:32].hex()
            self.output.write(
                f"[{self.count:06d}] {pkt:12s} {tgt:10s} "
                f"room={room:6s} user={user:8s} seq={seq:5d} "
                f"payload={plen:5d}B  {preview}\n"
            )

        self.output.flush()

    def close(self):
        if self.output_path and self.output:
            self.output.close()


def make_processor(args):
    logger = AuditLogger(args)

    def process(wire: bytes) -> bytes:
        hdr, payload = decode_packet(wire)

        if logger.filter_types is None or hdr["pkt_type"] in logger.filter_types:
            logger.log(hdr, payload)

        return wire  # always pass through

    return process


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Audit log interceptor")
    ap.add_argument("--format", choices=["text", "json", "csv"], default="text",
                    help="Output format (default: text)")
    ap.add_argument("--output", help="Output file path (default: stderr)")
    ap.add_argument("--type", action="append",
                    help="Only log this packet type: RawMotion/AiEvent/SystemCmd/Heartbeat (repeatable)")
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix socket server (path)")
    args = ap.parse_args()

    try:
        server_main(args, make_processor(args))
    finally:
        # Flush and close output on exit
        pass
