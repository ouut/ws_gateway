# ST-GCN Pose Embedding Interceptor

Real-time motion embedding via Unix socket. Receives MediaPipe ARKit body
data from ws_gateway, extracts 12 COCO body joints, computes a 256-dim
ST-GCN motion embedding, and appends it to the payload.

## Architecture

```
┌──────────┐     wire packet       ┌──────────────────────┐     enriched packet    ┌──────────┐
│ Gateway  │ ───────────────────►  │  stgcn_interceptor   │ ────────────────────►  │ Gateway  │
│  :8080   │ ◄───────────────────  │                      │ ◄────────────────────  │  :8080   │
└──────────┘     Unix socket        └──────────────────────┘     Unix socket        └──────────┘
                                          │
                          ┌───────────────┼───────────────┐
                          ▼               ▼               ▼
                     ARKit parse     COCO12 extract   ST-GCN model
                     (2652B → 91     (91 → 12 joints)  (window → 256d
                      joint pos)                        embedding)
```

## Data Format

```
Input:  [24B gateway header][2652B ARKit body payload (91 joints × 7 floats)]
Output: [24B gateway header][2652B original + 4B embed_len(256) + 1024B embedding(256×float32)]
```

Only `RawMotion` packets are processed. Other types pass through unchanged.

## Quick Start

### 1. Install dependencies

```bash
pip install torch numpy
```

### 2. Start the interceptor

```bash
python3 stgcn_interceptor.py --unix /tmp/stgcn.sock
```

### 3. Start gateway with interceptor

```bash
# TOML config:
[[interceptors]]
type = "unix"
path = "/tmp/stgcn.sock"

./gateway --config gateway.toml

# Or CLI:
./gateway --intercept-socket /tmp/stgcn.sock
```

## Output Log

```
[stgcn] model loaded: stgcn_pretrained.pth (10 classes, device=cpu, window=15)
[listen] Unix /tmp/stgcn.sock
[stgcn] room=ninja1  frame=#00001 buf=1/15  payload=2652→2652B  ·buffering
[stgcn] room=ninja1  frame=#00002 buf=2/15  payload=2652→2652B  ·buffering
...
[stgcn] room=ninja1  frame=#00015 buf=15/15 payload=2652→3680B ⚡embed
[stgcn] room=ninja1  frame=#00016 buf=15/15 payload=2652→3680B ⚡embed
```

## Embedding Format

Appended to end of original ARKit payload:

```
Offset  Size  Field
0       4B    embedding dimension (uint32 LE = 256)
4       1024B 256 × float32 LE (L2-normalized)
─────────────────
Total   1028B
```

Parse in downstream consumer:

```python
import struct
payload = ...  # received enriched payload
arkit_data = payload[:2652]  # original ARKit data
if len(payload) >= 2652 + 4:
    embed_len = struct.unpack("<I", payload[2652:2656])[0]
    embedding = struct.unpack(f"<{embed_len}f", payload[2656:2656 + embed_len * 4])
```

## Files

| File | Source | Description |
|------|--------|-------------|
| `stgcn_interceptor.py` | New | Unix socket interceptor with ST-GCN pipeline |
| `stgcn.py` | capstone_server | ST-GCN model definition (GraphConv + STGCNBlock) |
| `pose_coco12.py` | capstone_server | COCO12 joint mapping, ARKit→COCO12 conversion, normalization |
| `arkit_parser.py` | capstone_server | 2652-byte ARKit body frame parser |
| `stgcn_pretrained.pth` | capstone_server | Pre-trained model weights |
