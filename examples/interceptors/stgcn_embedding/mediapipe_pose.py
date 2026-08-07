"""
MediaPipe Pose COCO12 format parser.

Payload format (body mode, 146 bytes):
  [1B mode=0x02][1B joint_count=12][12×(x,y,z) float32 LE]
  = 2 + 12×12 = 146 bytes

This maps MediaPipe's 33 landmarks to the 12 COCO joints needed by ST-GCN.

MediaPipe landmark indices (0-32):
  0:Nose 1-4:Eyes 5-6:Ears 7-8:Ears 9-10:Mouth
  11:L_Shoulder 12:R_Shoulder 13:L_Elbow 14:R_Elbow
  15:L_Wrist 16:R_Wrist 17:L_Pinky 18:R_Pinky
  19:L_Index 20:R_Index 21:L_Thumb 22:R_Thumb
  23:L_Hip 24:R_Hip 25:L_Knee 26:R_Knee
  27:L_Ankle 28:R_Ankle 29:L_Heel 30:R_Heel
  31:L_Foot_Index 32:R_Foot_Index

COCO12 mapping (subset of above):
  [11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28]
"""

import struct
from typing import Optional
import numpy as np

# ── Constants ──────────────────────────────────────────────────────────

MP_PAYLOAD_SIZE = 146        # 2 + 12×12
MP_MODE_BODY = 0x02
MP_JOINT_COUNT = 12

# MediaPipe indices → COCO12 order
MP_TO_COCO12_IDX = [11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28]

COCO12_NAMES = [
    "L_shoulder", "R_shoulder",
    "L_elbow", "R_elbow",
    "L_wrist", "R_wrist",
    "L_hip", "R_hip",
    "L_knee", "R_knee",
    "L_ankle", "R_ankle",
]


# ── Parser ─────────────────────────────────────────────────────────────

def parse_mediapipe_coco12(payload: bytes) -> Optional[np.ndarray]:
    """
    Parse a 146-byte MediaPipe COCO12 payload → (12, 3) float32 array.

    Returns None if the payload is too short or has wrong mode.
    """
    if len(payload) < MP_PAYLOAD_SIZE:
        return None

    mode = payload[0]
    count = payload[1]

    if mode != MP_MODE_BODY or count != MP_JOINT_COUNT:
        return None

    out = np.zeros((MP_JOINT_COUNT, 3), dtype=np.float32)
    off = 2
    for i in range(MP_JOINT_COUNT):
        x = struct.unpack_from("<f", payload, off)[0]
        y = struct.unpack_from("<f", payload, off + 4)[0]
        z = struct.unpack_from("<f", payload, off + 8)[0]
        out[i] = (x, y, z)
        off += 12

    return out


def is_mediapipe_format(payload: bytes) -> bool:
    """Auto-detect MediaPipe COCO12 payload format."""
    return (
        len(payload) == MP_PAYLOAD_SIZE
        and payload[0] == MP_MODE_BODY
        and payload[1] == MP_JOINT_COUNT
    )


def print_joint_info(coco12: np.ndarray):
    """Debug: print joint positions."""
    for i, name in enumerate(COCO12_NAMES):
        x, y, z = coco12[i]
        print(f"  {name:12s}: ({x:+.4f}, {y:+.4f}, {z:+.4f})")


# ── Self-test ───────────────────────────────────────────────────────────

if __name__ == "__main__":
    # Build a synthetic MediaPipe payload
    payload = bytearray(MP_PAYLOAD_SIZE)
    payload[0] = MP_MODE_BODY
    payload[1] = MP_JOINT_COUNT
    off = 2
    for i in range(MP_JOINT_COUNT):
        struct.pack_into("<fff", payload, off,
                          float(i) * 0.1,       # x
                          float(i) * 0.1 + 0.5, # y
                          float(i) * 0.01)      # z
        off += 12

    result = parse_mediapipe_coco12(bytes(payload))
    assert result is not None
    assert result.shape == (12, 3)
    assert is_mediapipe_format(bytes(payload))
    print(f"✅ MediaPipe COCO12 parser OK — shape: {result.shape}")
    print_joint_info(result)
