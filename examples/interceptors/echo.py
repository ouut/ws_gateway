#!/usr/bin/env python3
"""
echo.py — Pass-through interceptor (baseline / reference).

Reads wire-format packets, returns them unchanged.  Useful as:
  - A starting template for your own interceptor
  - A connectivity test: if echo works, the pipe is healthy
  - A performance baseline: measure the overhead of IPC alone

Usage:
  # stdin/stdout mode (for --intercept-cmd)
  python3 echo.py

  # TCP server mode (for --intercept-tcp 127.0.0.1:9000)
  python3 echo.py --tcp 127.0.0.1:9000

  # Unix socket server mode (for --intercept-socket /tmp/gw.sock)
  python3 echo.py --unix /tmp/gw.sock

Gateway:
  ./gateway --intercept-cmd python3 examples/interceptors/echo.py
  ./gateway --intercept-tcp 127.0.0.1:9000
  ./gateway --intercept-socket /tmp/gw.sock
"""

import argparse
import sys

# Add parent dir to path so examples can import protocol.py
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from protocol import (
    decode_packet,
    read_packet,
    write_packet,
    server_main,
)


def process(wire: bytes) -> bytes:
    """Echo: return packet unchanged."""
    hdr, payload = decode_packet(wire)
    print(f"[echo] {hdr['pkt_type_name']} {hdr['tgt_type_name']} "
          f"room={hdr['room_id']} user={hdr['user_id']} seq={hdr['seq']} "
          f"payload={len(payload)}B", file=sys.stderr)
    return wire


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Echo interceptor — pass-through")
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix socket server (path)")
    args = ap.parse_args()

    server_main(args, process)
