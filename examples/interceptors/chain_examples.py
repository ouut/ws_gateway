#!/usr/bin/env python3
"""
chain_example.sh — Demonstrates chaining multiple interceptors together.

This script shows how to compose multiple external processors into a pipeline
using the gateway's ChainInterceptor (via repeated --intercept-* flags).

Each processor runs as a TCP server on its own port, and the gateway chains
them in order.
"""

# This is a documentation script, not executable Python.
# The examples below show real commands you can run.

import sys

EXAMPLES = r"""
╔══════════════════════════════════════════════════════════════════════════╗
║               ws_gateway Interceptor Chain Examples                      ║
╚══════════════════════════════════════════════════════════════════════════╝

All examples assume you're in the ws_gateway directory.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Example 1:  Auth → Audit
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Filter out unauthorized packets, then log the rest.

  # Terminal 1: start processors
  python3 examples/interceptors/auth_filter.py --allow-room ninja1 --tcp 127.0.0.1:9001 &
  python3 examples/interceptors/audit_log.py --format json --output /tmp/audit.jsonl --tcp 127.0.0.1:9002 &

  # Terminal 2: start gateway with chain
  ./gateway \
    --intercept-tcp 127.0.0.1:9001 \
    --intercept-tcp 127.0.0.1:9002

  # Packets flow: gateway → auth (:9001) → audit (:9002) → gateway → route


━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Example 2:  Transform → AI Enrich
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Compress sensor data, then run AI inference on the compressed payload.

  # Terminal 1
  python3 examples/interceptors/transform.py --compress --tcp 127.0.0.1:9001 &
  python3 examples/interceptors/ai_enrich.py --tcp 127.0.0.1:9002 &

  # Terminal 2
  ./gateway \
    --intercept-tcp 127.0.0.1:9001 \
    --intercept-tcp 127.0.0.1:9002


━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Example 3:  Local + Remote (Mixed backends)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Local Unix socket for fast filtering, remote TCP for GPU AI inference.

  # Local machine
  python3 examples/interceptors/auth_filter.py --allow-room ninja1 --unix /tmp/auth.sock &
  ./gateway \
    --intercept-socket /tmp/auth.sock \
    --intercept-tcp 192.168.1.100:9000


━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Example 4:  Audit → Transform → Echo (Debug chain)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Debug a chain: log before and after transformation.

  # Terminal 1
  python3 examples/interceptors/audit_log.py --tcp 127.0.0.1:9001 &
  python3 examples/interceptors/transform.py --xor 0xAA --tcp 127.0.0.1:9002 &
  python3 examples/interceptors/echo.py --tcp 127.0.0.1:9003 &

  # Terminal 2
  ./gateway \
    --intercept-tcp 127.0.0.1:9001 \
    --intercept-tcp 127.0.0.1:9002 \
    --intercept-tcp 127.0.0.1:9003


━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Example 5:  Subprocess chain (no external servers needed)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Simplest setup — everything runs as subprocesses.

  ./gateway \
    --intercept-cmd python3 examples/interceptors/auth_filter.py --allow-room lobby \
    --intercept-cmd python3 examples/interceptors/audit_log.py --format text

  # Note: multiple --intercept-cmd share stdin/stdout,
  # so chaining via subprocess requires the last one to be the transform,
  # or use TCP/Unix servers for multi-step chains.
"""

if __name__ == "__main__":
    print(EXAMPLES)
