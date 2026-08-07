#!/usr/bin/env python3
"""
transform.py — Payload transformation interceptor.

Use case: modify payload content in-flight without changing routing info.
Demonstrates several built-in transforms.

Built-in transforms:
  --compress      Compress payload with zlib (level 6)
  --decompress    Decompress zlib-compressed payload
  --base64        Base64-encode the payload
  --xor KEY       XOR each payload byte with KEY (0-255), simple "encryption"
  --truncate N    Truncate payload to N bytes
  --prefix HEX    Prepend hex bytes to payload

Chain transforms: they apply in the order given on the command line.
  Example: --compress --base64

Usage:
  # Compress RawMotion data to save bandwidth
  python3 transform.py --compress

  # Simple XOR obfuscation with key 0x5A
  python3 transform.py --xor 0x5A

  # Compress then base64-encode (applied in order)
  python3 transform.py --compress --base64

Gateway:
  ./gateway --intercept-cmd "python3 examples/interceptors/transform.py --compress"
"""

import argparse
import base64
import struct
import sys
import zlib

import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from protocol import (
    decode_packet, replace_payload, read_packet, write_packet, server_main,
)


class Transformer:
    def __init__(self, args):
        self.steps: list[tuple[str, dict]] = []

        if args.compress:
            self.steps.append(("compress", {}))
        if args.decompress:
            self.steps.append(("decompress", {}))
        if args.base64:
            self.steps.append(("base64", {}))
        if args.xor is not None:
            self.steps.append(("xor", {"key": args.xor}))
        if args.truncate is not None:
            self.steps.append(("truncate", {"n": args.truncate}))
        if args.prefix is not None:
            self.steps.append(("prefix", {"hex_str": args.prefix}))

        if not self.steps:
            print("[warn] no transforms specified, acting as pass-through", file=sys.stderr)

    def apply(self, payload: bytes) -> bytes:
        """Apply all steps to the payload in order."""
        data = payload
        for name, opts in self.steps:
            if name == "compress":
                data = zlib.compress(data, level=6)
            elif name == "decompress":
                data = zlib.decompress(data)
            elif name == "base64":
                data = base64.b64encode(data)
            elif name == "xor":
                key = opts["key"]
                data = bytes(b ^ key for b in data)
            elif name == "truncate":
                n = opts["n"]
                data = data[:n]
            elif name == "prefix":
                prefix = bytes.fromhex(opts["hex_str"])
                data = prefix + data
        return data

    def step_names(self) -> str:
        return " → ".join(name for name, _ in self.steps) or "pass-through"


def make_processor(args):
    transformer = Transformer(args)

    def process(wire: bytes) -> bytes:
        hdr, payload = decode_packet(wire)
        new_payload = transformer.apply(payload)

        # Update wire packet with transformed payload
        if new_payload != payload:
            print(f"[transform] {hdr['pkt_type_name']} room={hdr['room_id']} "
                  f"user={hdr['user_id']} seq={hdr['seq']} "
                  f"{transformer.step_names()}: "
                  f"{len(payload)}→{len(new_payload)}B",
                  file=sys.stderr)
            return replace_payload(wire, new_payload)
        else:
            return wire

    return process


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Payload transformer interceptor")
    ap.add_argument("--compress", action="store_true", help="Compress payload with zlib")
    ap.add_argument("--decompress", action="store_true", help="Decompress zlib payload")
    ap.add_argument("--base64", action="store_true", help="Base64-encode payload")
    ap.add_argument("--xor", type=lambda x: int(x, 0), help="XOR each byte with key (0-255)")
    ap.add_argument("--truncate", type=int, help="Truncate payload to N bytes")
    ap.add_argument("--prefix", help="Prepend hex bytes (e.g. 'aabbcc')")
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix socket server (path)")
    args = ap.parse_args()

    server_main(args, make_processor(args))
