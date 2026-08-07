#!/usr/bin/env python3
"""
ai_enrich.py — Simulate AI inference enrichment.

Use case: an external AI model inspects incoming packets and appends
predictions.  This example simulates the pattern:
  - For RawMotion packets: "predict" an action label (demonstrates payload
    inspection + enrichment for sensor data)
  - For AiEvent packets: append confidence score (demonstrates metadata
    augmentation)
  - For other packet types: pass through unchanged

Usage:
  # stdin/stdout mode (for --intercept-cmd)
  python3 ai_enrich.py

  # TCP server mode (for remote GPU server pattern)
  python3 ai_enrich.py --tcp 0.0.0.0:9000

Gateway:
  # Local AI processing
  ./gateway --intercept-cmd "python3 examples/interceptors/ai_enrich.py"

  # Remote GPU inference server
  ./gateway --intercept-tcp 192.168.1.100:9000
"""

import argparse
import struct
import sys

import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from protocol import (
    PKT_RAW_MOTION, PKT_AI_EVENT, TGT_BROADCAST, TGT_UNICAST,
    decode_packet, encode_packet, replace_payload,
    read_packet, write_packet, server_main,
)

# Simulated "AI model" — a lookup table of action labels
# In production this would be a real model (ONNX, PyTorch, etc.)
ACTION_LABELS = {
    0: "idle",
    1: "walk",
    2: "run",
    3: "jump",
    4: "punch",
    5: "kick",
}


def predict_action(payload: bytes) -> int:
    """Fake AI prediction: hash the payload to pick a label.

    In production, replace this with real model inference.
    """
    if not payload:
        return 0
    # Simple byte-sum based "prediction" — purely for demonstration
    return sum(payload) % len(ACTION_LABELS)


def compute_confidence(payload: bytes) -> float:
    """Fake confidence score based on payload size.

    In production this is the model's output logit / softmax score.
    """
    if not payload:
        return 0.0
    # Larger payload → "higher confidence" (purely illustrative)
    return min(0.99, 0.5 + (len(payload) % 100) / 200.0)


def process(wire: bytes) -> bytes:
    hdr, payload = decode_packet(wire)

    if hdr["pkt_type"] == PKT_RAW_MOTION:
        # Simulate action recognition on motion data
        action_id = predict_action(payload)
        label = ACTION_LABELS.get(action_id, "unknown")
        confidence = compute_confidence(payload)

        # Append AI result as structured bytes:
        # [1B action_id][4B float confidence][N B label_str]
        enrich = struct.pack("!Bf", action_id, confidence) + label.encode()
        new_payload = payload + enrich

        print(f"[ai] RawMotion room={hdr['room_id']} user={hdr['user_id']} "
              f"seq={hdr['seq']} predicted={label} "
              f"conf={confidence:.2f} payload={len(payload)}→{len(new_payload)}B",
              file=sys.stderr)
        return replace_payload(wire, new_payload)

    elif hdr["pkt_type"] == PKT_AI_EVENT:
        # Simulate confidence scoring on existing AI events
        confidence = compute_confidence(payload)

        # Append 4-byte float confidence
        enrich = struct.pack("!f", confidence)
        new_payload = payload + enrich

        print(f"[ai] AiEvent room={hdr['room_id']} user={hdr['user_id']} "
              f"seq={hdr['seq']} conf={confidence:.2f} "
              f"payload={len(payload)}→{len(new_payload)}B",
              file=sys.stderr)
        return replace_payload(wire, new_payload)

    else:
        # SystemCmd, Heartbeat — pass through
        print(f"[ai] {hdr['pkt_type_name']} room={hdr['room_id']} "
              f"user={hdr['user_id']} pass-through", file=sys.stderr)
        return wire


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="AI enrichment interceptor")
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix socket server (path)")
    args = ap.parse_args()

    server_main(args, process)
