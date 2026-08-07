# Rust Smart Gateway (ws_gateway)

A single-binary, high-performance binary data bus for real-time message routing between motion sensors, web frontends, and AI prediction nodes — with **pluggable data-plane interception** and **control-plane lifecycle hooks**.

## Architecture

```
                               ┌── pre_route (data-plane) ──┐
 [Sensor / UDP] :9999 ──► decode ──┤                         ├──► Router ──► dispatch ──┬──► WS frame
 [Browser / WS]  :8080 ──► decode ──┤                         │                          │
                               └──────────────────────────┘    ┌── post_route ──┐        │
                                                                └────────────────┘        │
                                                                                          │
 [Lifecycle Events] ◄── fire-and-forget ── register / unregister / kick ◄─────────────────┘
       :lifecycle-socket/tcp/cmd
```

**Two independent pluggable systems:**

| System | Scope | Pattern | CLI prefix |
|--------|-------|---------|------------|
| **Interceptor** (data-plane) | Every packet in/out | Request-response, chainable | `--intercept-*` |
| **Lifecycle Hook** (control-plane) | Connection events | Fire-and-forget, single backend | `--lifecycle-*` |

## Quick Start

### Download

Download the binary for your platform from [Releases](https://github.com/ouut/ws_gateway/releases):

| Platform | File |
|---|---|
| Linux x86_64 | `gateway-linux-x86_64` |
| Linux ARM64 | `gateway-linux-aarch64` |
| Windows x86_64 | `gateway-windows-x86_64.exe` |
| macOS (Intel / Apple Silicon) | Build from source |

### Run

```bash
# All defaults
./gateway

# Custom ports
./gateway --ws 0.0.0.0:3000 --metrics 0.0.0.0:3001

# With config file
./gateway --config gateway.toml

# CLI overrides config values
./gateway --config gateway.toml --ws 127.0.0.1:9099
```

**Listening ports:**

| Port | Protocol | Purpose |
|---|---|---|
| 8080 | HTTP / WebSocket | WS connections + static files |
| 9999 | UDP | Sensor data ingestion |
| 9090 | HTTP | Prometheus metrics |

### Build from source

**Prerequisites:** Rust 1.70+

```bash
git clone https://github.com/ouut/ws_gateway.git
cd ws_gateway
cargo build --release && ./target/release/gateway
```

---

## Interception System

### Two interception points

The gateway exposes **two hooks** in the data path, each serving a different purpose:

| Hook | Location | Input | Output | Frequency |
|------|----------|-------|--------|-----------|
| **pre_route** | After decode, before routing | `(PacketHeader, Bytes payload)` | `Option<(PacketHeader, Bytes)>` — `None` = drop | Once per incoming packet |
| **post_route** | After encode, before channel push | Full wire-format `Bytes` | `Option<Bytes>` — `None` = drop for this user | Once per delivery target |

```
UDP :9999 ─┐
            ├─► decode() ──► [pre_route] ──► Router::route()
WS  :8080 ─┘                                      │
                                                  ▼
    ┌───────────────────────────────── [post_route] ──► user channel ──► WS frame
    │  (called per-user: N times for broadcast, 1 time for unicast)
```

**pre_route** is for **ingress concerns**: auth, validation, routing modification.  
**post_route** is for **egress concerns**: per-user transform, AI enrichment, content filtering.

### Four backends (shared by both pre_route and post_route)

| Backend | CLI Flag | Transport | Latency | Best for |
|---------|----------|-----------|---------|----------|
| **Noop** | *(default)* | — | 0 µs | Production when no interception needed |
| **UnixSocket** | `--intercept-socket` | Unix domain socket | ~5–20 µs | Local IPC, lowest latency |
| **TCP** | `--intercept-tcp` | TCP (local or remote) | ~100 µs+ | Remote GPU servers, cross-host |
| **Subprocess** | `--intercept-cmd` | Child stdin/stdout | ~10–50 µs | Simplest setup, no extra server |

### Wire protocol (all backends)

Every backend uses the same **length-prefixed binary protocol**:

```
Request:  [4 bytes BE total_len][24 bytes header][N bytes payload]
Response: [4 bytes BE total_len][24 bytes header][N bytes payload]
          → response with total_len=0 means DROP this packet
```

The external process receives the **complete wire-format packet** (24-byte header + payload), so it can use the same `gateway-protocol` encode/decode functions.  No handshake, no auth — pure data.

### Chain & Direction (composability)

**ChainInterceptor** — multiple backends in sequence:

```bash
# auth → AI inference, in order
./gateway \
  --intercept-socket /tmp/auth.sock \
  --intercept-tcp 192.168.1.100:9000
```

Each interceptor's output feeds the next.  If any returns `None` (drop), the chain stops.

**Directional mode** — different backends for pre_route vs post_route:

```bash
# pre_route: auth + validation (ingress only)
# post_route: AI enrichment per user (egress only)
./gateway \
  --intercept-pre-socket /tmp/auth.sock \
  --intercept-post-tcp 10.0.0.5:9000
```

This wires `SplitInterceptor` internally — zero protocol change, external processors work unchanged.

Directional mode ignores `--intercept-*` (no pre/post) flags.  Use one or the other, not both.

### Configuration file (TOML)

All settings can be placed in a TOML config file:

```toml
# gateway.toml
[network]
udp = "0.0.0.0:9999"
ws = "0.0.0.0:8080"

[[interceptors]]
type = "unix"
path = "/tmp/auth.sock"

[[interceptors]]
type = "tcp"
addr = "10.0.0.5:9000"

[lifecycle]
type = "unix"
path = "/tmp/lifecycle.sock"
```

```bash
./gateway --config gateway.toml
# CLI flags override config: --ws 0.0.0.0:3000 takes precedence
```

Priority: **CLI > config file > built-in defaults**.  Interceptors from config and CLI are merged (config first, CLI appended).

See [`gateway.example.toml`](gateway.example.toml) for a complete annotated example.

---

## Lifecycle Hooks (control-plane)

Fire-and-forget notifications for connection-level events.  Unlike data-plane interceptors (per-packet, request-response), lifecycle hooks are **one-way**: the gateway sends an event and does not wait.

### Five events

| Event | Code | Trigger |
|-------|------|---------|
| `ROOM_CREATED` | 0x04 | First user joins an empty room |
| `USER_JOINED` | 0x01 | WebSocket connection registered |
| `USER_LEFT` | 0x02 | Connection closed (normal, timeout, or force-disconnect) |
| `USER_KICKED` | 0x03 | Duplicate (room, user) — old connection evicted |
| `ROOM_DESTROYED` | 0x05 | Last user leaves, room removed |

### Wire format

```
Frame: [4 bytes BE total_len][1B event_type][1B room_len][room bytes][1B user_len][user bytes]
```

`user_len` is 0 for `ROOM_CREATED` and `ROOM_DESTROYED` (no user associated).

### Usage

```bash
# Monitor all room/user activity as text
./gateway --lifecycle-cmd "python3 examples/interceptors/lifecycle_monitor.py"

# JSON output to file for analytics
./gateway --lifecycle-cmd "python3 examples/interceptors/lifecycle_monitor.py --format json --output /tmp/events.jsonl"

# Remote monitoring over TCP
./gateway --lifecycle-tcp 10.0.0.100:9001
```

---

## Complete examples

Ready-to-run Python processors in [`examples/interceptors/`](examples/interceptors/):

| File | Use case |
|------|----------|
| [`echo.py`](examples/interceptors/echo.py) | Pass-through baseline / template |
| [`auth_filter.py`](examples/interceptors/auth_filter.py) | Room/user/type allow/deny filter |
| [`ai_enrich.py`](examples/interceptors/ai_enrich.py) | AI inference simulation (append predictions) |
| [`audit_log.py`](examples/interceptors/audit_log.py) | Text/JSON/CSV audit logging |
| [`transform.py`](examples/interceptors/transform.py) | Payload transform (compress, XOR, base64, truncate) |
| [`lifecycle_monitor.py`](examples/interceptors/lifecycle_monitor.py) | Room/user lifecycle event monitor |
| [`online_tracker.py`](examples/interceptors/online_tracker.py) | Real-time room/user online state tracker |
| [`chain_examples.py`](examples/interceptors/chain_examples.py) | 5 chain composition scenarios |
| [`protocol.py`](examples/interceptors/protocol.py) | Shared protocol library (header encode/decode, I/O, server framework) |

See [examples/interceptors/README.md](examples/interceptors/README.md) for full docs.

### 30-second demo

```bash
# Terminal 1: start echo processor
python3 examples/interceptors/echo.py --unix /tmp/gw.sock

# Terminal 2: gateway with interceptor + lifecycle monitor
./gateway \
  --intercept-socket /tmp/gw.sock \
  --lifecycle-cmd "python3 examples/interceptors/lifecycle_monitor.py"
```

### Real-world chains

```bash
# Chain: auth → AI enrichment
./gateway \
  --intercept-socket /tmp/auth.sock \
  --intercept-tcp 192.168.1.100:9000

# Chain: compress → remote processing → audit log
./gateway \
  --intercept-cmd "python3 examples/interceptors/transform.py --compress" \
  --intercept-tcp 10.0.0.5:9000 \
  --lifecycle-cmd "python3 examples/interceptors/lifecycle_monitor.py --format json"
```

---

## Client Integration

### WebSocket (browser / AI client)

```
ws://host:8080/ws?room=<ROOM>&user=<USER>
```

Parameters:
- `room` — Room ID, max 6 ASCII bytes
- `user` — User ID, max 8 ASCII bytes
- No authentication (trusted LAN only)

**Example:**

```javascript
const ws = new WebSocket('ws://localhost:8080/ws?room=ninja1&user=player_A');
ws.binaryType = 'arraybuffer';

ws.onmessage = (event) => {
    const data = new Uint8Array(event.data);
    const packet = gatewayProtocol.decode(data);
    console.log(packet.roomId, packet.payload);
};

ws.send(encodedBytes);
```

### JavaScript SDK

```javascript
import { encode, decode, PKT_AI_EVENT, TGT_UNICAST } from './gateway_protocol.js';

const wire = encode({
    version: 0x02, pktType: PKT_AI_EVENT, tgtType: TGT_UNICAST,
    roomId: 'ninja1', userId: 'ai_bot', seq: 42,
    payload: new Uint8Array([0x02]),
});
ws.send(wire);
```

### Python SDK

```python
from gateway_protocol import encode, decode, PKT_AI_EVENT, TGT_BROADCAST

wire = encode(
    version=0x02, pkt_type=PKT_AI_EVENT, tgt_type=TGT_BROADCAST,
    room_id="ninja1", user_id="ai_bot", seq=42,
    payload=b'\x02'
)
```

---

## Protocol

24-byte fixed-length binary header (big-endian):

```
Offset:0      1        2        3        4         10        18         22   24
     +------+--------+--------+--------+---------+---------+----------+------+
     |Ver(1)|PktTy(1)|TgtTy(1)|Resv(1) |RoomID(6)|UserID(8)|Seq(4,BE)|Len(2,BE)|
     +------+--------+--------+--------+---------+---------+----------+------+
```

| Field | Offset | Size | Description |
|---|---|---|---|
| Version | 0 | 1B | `0x02` |
| Packet Type | 1 | 1B | `0x01` RawMotion / `0x02` AiEvent / `0x03` SystemCmd / `0x04` Heartbeat |
| Target Type | 2 | 1B | `0x01` Broadcast / `0x02` Unicast |
| Reserved | 3 | 1B | Must be `0x00` |
| Room ID | 4 | 6B | Fixed-length ASCII, right-padded with `\0` |
| User ID | 10 | 8B | Same as above |
| Sequence | 18 | 4B | u32 BE, monotonically increasing per sender |
| Length | 22 | 2B | u16 BE, payload byte count |

See [protocol.md](doc/gateway-protocol/protocol.md) for full details.

---

## CLI Reference

### Network

| Flag | Default | Description |
|------|---------|-------------|
| `--config <PATH>` | — | TOML config file (CLI overrides config values) |
| `--udp <ADDR>` | `0.0.0.0:9999` | UDP listen address |
| `--ws <ADDR>` | `0.0.0.0:8080` | WebSocket + static files listen address |
| `--metrics <ADDR>` | `0.0.0.0:9090` | Prometheus metrics listen address |
| `--public-dir <DIR>` | `./public` | Static files directory |

### Data-plane interception

| Flag | Default | Description |
|------|---------|-------------|
| `--intercept-socket <PATH>` | — | Unix socket — both pre_route + post_route (repeatable) |
| `--intercept-tcp <ADDR>` | — | TCP — both directions (repeatable) |
| `--intercept-cmd <CMD> [ARGS]...` | — | Subprocess — both directions |
| `--intercept-pre-socket <PATH>` | — | Unix socket — **pre_route only** (repeatable) |
| `--intercept-pre-tcp <ADDR>` | — | TCP — pre_route only (repeatable) |
| `--intercept-pre-cmd <CMD> [ARGS]...` | — | Subprocess — pre_route only |
| `--intercept-post-socket <PATH>` | — | Unix socket — **post_route only** (repeatable) |
| `--intercept-post-tcp <ADDR>` | — | TCP — post_route only (repeatable) |
| `--intercept-post-cmd <CMD> [ARGS]...` | — | Subprocess — post_route only |
| `--intercept-timeout-ms <MS>` | `100` | Per-packet timeout |

> `--intercept-pre-*` + `--intercept-post-*` enable directional mode.  
> When directional flags are present, bare `--intercept-*` flags are **ignored**.

### Control-plane lifecycle

| Flag | Default | Description |
|------|---------|-------------|
| `--lifecycle-socket <PATH>` | — | Unix socket event sink |
| `--lifecycle-tcp <ADDR>` | — | TCP event sink |
| `--lifecycle-cmd <CMD> [ARGS]...` | — | Subprocess event sink |
| `--lifecycle-timeout-ms <MS>` | `200` | Event delivery timeout |

### Examples

```bash
# All defaults (no interception)
./gateway

# Config file
./gateway --config gateway.toml

# Config + CLI override
./gateway --config gateway.toml --ws 0.0.0.0:3000

# Data-plane shared chain (both pre_route + post_route)
./gateway --intercept-socket /tmp/auth.sock --intercept-tcp 10.0.0.5:9000

# Data-plane directional (pre ≠ post)
./gateway --intercept-pre-socket /tmp/auth.sock --intercept-post-tcp 10.0.0.5:9000

# Data-plane + control-plane
./gateway \
  --intercept-cmd "python3 ai_enrich.py" \
  --lifecycle-socket /tmp/lifecycle.sock

# Full production config
./gateway --config production.toml
```

### Internal constants

| Constant | Value |
|---|---|
| `PING_INTERVAL` | 10 s |
| `PONG_TIMEOUT` | 30 s |
| `CHANNEL_CAPACITY` | 64 |
| `DEFAULT_INTERCEPT_TIMEOUT_MS` | 100 |
| `DEFAULT_LIFECYCLE_TIMEOUT_MS` | 200 |

---

## Metrics

Visit `http://host:9090/metrics` for Prometheus-format metrics:

| Metric | Description |
|---|---|
| `active_connections_total` | Active connections (labeled by room) |
| `active_rooms_total` | Active rooms |
| `packets_routed_total` | Packets routed (labeled by Packet Type / Target Type) |
| `packets_dropped_total` | Packets dropped (labeled by drop reason) |
| `route_latency_seconds` | Route latency histogram |

---

## Testing

```bash
# Unit tests (40)
cargo test --bins

# Integration tests (13) — single-threaded, spawn real gateway
cargo test --test integration_test -- --test-threads=1

# Stress test (100 clients × 50 msgs)
cargo run --example stress --release -- --clients 100 --messages 50 --ws 8080
```

### Results (localhost, release build, 100 clients × 50 msgs)

| Metric | Baseline (no intercept) | With lifecycle hook |
|---|---|---|
| Throughput | 555,556 msg/s | 312,500 msg/s |
| P99 latency | < 10 µs | < 10 µs |
| Max latency | 1,741 µs | 3,149 µs |

> PRD target: P99 < 500 µs.  Interceptor overhead is negligible at the data-plane level.

---

## Project Structure

```
ws_gateway/
├── src/
│   ├── main.rs                    # Entry point + CLI + config loading
│   ├── routing.rs                 # Routing core (DashMap, bounded channels)
│   ├── network.rs                 # UDP receiver + WS server + heartbeat
│   ├── intercept.rs               # Interceptor trait + 4 backends + Chain/Split
│   ├── lifecycle.rs               # Lifecycle hooks (join/leave/kick/create/destroy)
│   ├── observability.rs           # Logging + Prometheus metrics + shutdown
│   ├── config.rs                  # TOML config file loading
│   └── static_files.rs            # Static file serving (stub)
├── public/
│   ├── index.html                 # Landing page
│   ├── chat.html                  # Chat demo
│   └── gateway_protocol.js        # JS client SDK
├── tests/
│   └── integration_test.rs        # 13 integration tests
├── examples/
│   ├── stress.rs                  # Stress test benchmark
│   ├── intercept_echo.py          # Single-file reference processor
│   └── interceptors/              # Full interceptor example suite (8 files)
├── doc/
│   ├── gateway-protocol/          # Protocol crate (single source of truth)
│   ├── rust_gateway_prd_v3.md     # PRD
│   ├── multi_agent_orchestration.md
│   └── intercept.md               # Interceptor system detailed docs
├── client_sdk/
│   └── python/gateway_protocol.py # Python reference implementation
├── FAQ.md                         # Frequently asked questions (Chinese)
├── gateway.example.toml           # Annotated config file example
└── scripts/
    └── build.sh                   # Cross-compile + packaging
```

---

## Security

This gateway performs **no authentication and no data integrity checks**. It is designed for **trusted LAN environments only**.

- ❌ Never expose `:8080` (WS) or `:9999` (UDP) to the public internet
- ❌ Corrupted payloads are not detected — downstream consumers are responsible
- ✅ In production, place nginx/CDN in front for static assets; the gateway handles WS and UDP only
- ✅ Interceptor backends run on localhost/trusted network — the wire protocol has no auth layer

---

## License

MIT
