#!/usr/bin/env python3
"""
stgcn_interceptor.py — ST-GCN Pose Embedding via Unix Socket

Receives MediaPipe ARKit body-tracking packets from ws_gateway, extracts
12 COCO body joints, runs an ST-GCN model to compute a 256-dim motion
embedding, and appends it to the original payload.

                              ┌─────────────────────────┐
Gateway ──► Unix socket ──►  │  ARKit parse → COCO12    │
                              │  Sliding window (15帧)    │
                              │  ST-GCN → embedding(256)  │
                              │  Append to payload        │
Gateway ◄── Unix socket ◄──  └─────────────────────────┘

Data flow:
  Input:  [24B gateway header][2652B ARKit body payload]
  Output: [24B gateway header][2652B original + 4B len + 1024B embedding]

Usage:
  # Start the interceptor (Unix socket server)
  python3 stgcn_interceptor.py --unix /tmp/stgcn.sock

  # Gateway config (gateway.toml):
  [[interceptors]]
  type = "unix"
  path = "/tmp/stgcn.sock"

  # Or CLI:
  ./gateway --intercept-socket /tmp/stgcn.sock

Requirements:
  pip install torch numpy
  Model file: stgcn_pretrained.pth (in same directory)
"""

import argparse
import os
import signal
import socket
import struct
import sys
import time
from collections import deque
from typing import Optional

import numpy as np
import torch

# Add parent dir for protocol helpers
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from protocol import (
    HEADER_LEN, PKT_RAW_MOTION, PKT_NAMES,
    decode_header, encode_header, decode_packet, replace_payload,
    read_exact, write_packet, write_drop,
)

# Local ST-GCN modules
from stgcn import STGCN, clips_to_tensor
from pose_coco12 import (
    COCO12_NAMES, ARKIT_TO_COCO12, build_adjacency,
    normalize_skeleton, align_orientation_first_frame,
)
from arkit_parser import parse_payload, PAYLOAD_SIZE
from mediapipe_pose import parse_mediapipe_coco12, is_mediapipe_format, MP_PAYLOAD_SIZE

# ── Constants ──────────────────────────────────────────────────────────

WINDOW_SIZE = 15          # frames for ST-GCN (~0.5s @ 30fps)
EMBEDDING_DIM = 256       # ST-GCN output dimension
EMBEDDING_BYTES = EMBEDDING_DIM * 4  # 1024 bytes (float32 LE)


# ── ST-GCN Processor ───────────────────────────────────────────────────

class STGCNProcessor:
    """Maintains a sliding window of COCO12 poses and computes embeddings."""

    def __init__(self, model_path: str, window_size: int = WINDOW_SIZE):
        self.window_size = window_size
        self.device = "cuda" if torch.cuda.is_available() else "cpu"

        # Load model
        ckpt = torch.load(model_path, map_location=self.device, weights_only=True)
        num_class = len(ckpt.get("genres", [0] * 10))
        A = build_adjacency()
        self.model = STGCN(A, num_class=num_class).to(self.device)
        self.model.load_state_dict(ckpt["state_dict"])
        self.model.eval()

        # Per-room sliding window buffer
        self.buffers: dict[str, deque] = {}
        self.frame_counts: dict[str, int] = {}

        print(f"[stgcn] model loaded: {model_path} "
              f"({num_class} classes, device={self.device}, window={window_size})",
              file=sys.stderr)

    def _extract_coco12(self, raw_payload: bytes) -> Optional[np.ndarray]:
        """Parse payload → COCO12 (12,3) joint positions.

        Auto-detects format:
          - 2652B → ARKit (91 joints, 3D + quaternion)
          - 146B  → MediaPipe COCO12 (12 joints, xyz float32 LE)
        """
        # ARKit format
        if len(raw_payload) >= PAYLOAD_SIZE:
            bf = parse_payload(raw_payload)
            if bf is not None:
                out = np.zeros((12, 3), dtype=np.float32)
                for ci, cn in enumerate(COCO12_NAMES):
                    an = ARKIT_TO_COCO12[cn]
                    j = bf.get(an)
                    if j is not None:
                        out[ci] = j.position
                return out

        # MediaPipe COCO12 format
        if is_mediapipe_format(raw_payload):
            return parse_mediapipe_coco12(raw_payload)

        return None

    def process(self, wire: bytes):
        """Process one wire-format packet. Returns wire bytes or None (drop)."""
        if len(wire) < HEADER_LEN:
            return None

        hdr = decode_header(wire[:HEADER_LEN])
        payload = wire[HEADER_LEN:]
        room = hdr["room_id"]

        # Only process RawMotion packets
        if hdr["pkt_type"] != PKT_RAW_MOTION:
            return wire  # pass through

        # Accept both ARKit (2652B) and MediaPipe COCO12 (146B)
        if len(payload) < MP_PAYLOAD_SIZE:
            return wire  # too short for any known format

        # ── Extract COCO12 joints ──────────────────────────────────
        coco12 = self._extract_coco12(payload)
        if coco12 is None:
            return wire  # parse failed, pass through unchanged

        # ── Sliding window per room ────────────────────────────────
        if room not in self.buffers:
            self.buffers[room] = deque(maxlen=self.window_size)
            self.frame_counts[room] = 0
        buf = self.buffers[room]
        buf.append(coco12)
        self.frame_counts[room] += 1
        fc = self.frame_counts[room]

        # ── Compute embedding when buffer is full ──────────────────
        embedding_bytes = b""
        if len(buf) >= self.window_size:
            clip = np.array(buf, dtype=np.float32)  # (window, 12, 3)

            try:
                # Normalize (no orientation alignment — real-time mode)
                proc = normalize_skeleton(clip, center=True, scale=True)
                # Reshape for model: (1, C=3, T, V=12)
                x = clips_to_tensor(proc).to(self.device)
                emb = self.model.get_embedding(x)[0].cpu().numpy()  # (256,)
                embedding_bytes = (
                    struct.pack("<I", EMBEDDING_DIM) +
                    emb.astype(np.float32).tobytes()
                )
            except Exception as exc:
                print(f"[stgcn] embedding error: {exc}", file=sys.stderr)

        # ── Build enriched payload ─────────────────────────────────
        new_payload = payload + embedding_bytes

        print(f"[stgcn] room={room:8s} frame=#{fc:05d} "
              f"buf={len(buf)}/{self.window_size} "
              f"payload={len(payload)}→{len(new_payload)}B "
              f"{'⚡embed' if embedding_bytes else '·buffering'}",
              file=sys.stderr)

        # Replace payload preserving original header
        if embedding_bytes:
            return replace_payload(wire, new_payload)
        return wire


# ── Unix Socket Server ─────────────────────────────────────────────────

def run_unix_server(socket_path: str, processor: STGCNProcessor):
    """Listen on a Unix-domain socket, process packets one at a time."""
    try:
        os.unlink(socket_path)
    except OSError:
        pass

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(socket_path)
    server.listen(128)
    print(f"[listen] Unix {socket_path}", file=sys.stderr)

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

        try:
            stream = conn.makefile("rwb")
            while True:
                # Read length-prefixed packet
                try:
                    len_buf = read_exact(stream, 4)
                except EOFError:
                    break
                total_len = struct.unpack("!I", len_buf)[0]
                if total_len == 0:
                    continue
                wire = read_exact(stream, total_len)

                # Process
                result = processor.process(wire)

                # Write response
                if result is None:
                    stream.write(struct.pack("!I", 0))
                else:
                    stream.write(struct.pack("!I", len(result)))
                    stream.write(result)
                stream.flush()
        except Exception as e:
            print(f"[error] {e}", file=sys.stderr)
        finally:
            conn.close()

    server.close()
    os.unlink(socket_path)
    print("[shutdown]", file=sys.stderr)


# ── Main ───────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description="ST-GCN Pose Embedding Interceptor (Unix socket)"
    )
    ap.add_argument("--unix", default="/tmp/stgcn.sock",
                    help="Unix socket path (default: /tmp/stgcn.sock)")
    ap.add_argument("--model", default=None,
                    help="Path to stgcn_pretrained.pth (default: same dir)")
    ap.add_argument("--window", type=int, default=WINDOW_SIZE,
                    help=f"Sliding window size in frames (default: {WINDOW_SIZE})")
    args = ap.parse_args()

    model_path = args.model or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "stgcn_pretrained.pth"
    )

    if not os.path.exists(model_path):
        print(f"ERROR: model not found: {model_path}", file=sys.stderr)
        sys.exit(1)

    processor = STGCNProcessor(model_path, args.window)
    run_unix_server(args.unix, processor)


if __name__ == "__main__":
    main()
