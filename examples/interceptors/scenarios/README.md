# Interception Scenarios — Real-World Usage Guide

This directory contains end-to-end scenario examples showing **when** and **why**
to use each interception mode.

## Three Modes

```
┌─────────────────────────────────────────────────────────────────────────┐
│ MODE 1: BIDIRECTIONAL (--intercept-*)                                   │
│ Same processor for ingress AND egress.                                  │
│                                                                         │
│ UDP/WS ─► [pre_route ─► /tmp/filter.sock] ─► Router ─►                 │
│          [post_route ─► /tmp/filter.sock] ─► client                    │
│                                                                         │
│ USE WHEN: auth, validation, logging, format normalization              │
├─────────────────────────────────────────────────────────────────────────┤
│ MODE 2: DIRECTIONAL (--intercept-pre-* + --intercept-post-*)           │
│ Different processors for ingress vs egress.                             │
│                                                                         │
│ UDP/WS ─► [pre_route ─► /tmp/auth.sock] ─► Router ─►                   │
│          [post_route ─► 10.0.0.5:9000] ─► client                       │
│                                                                         │
│ USE WHEN: per-user enrichment, content filtering, adaptive delivery     │
├─────────────────────────────────────────────────────────────────────────┤
│ MODE 3: CONTROL-PLANE (--lifecycle-*)                                   │
│ Connection-level events, fire-and-forget.                               │
│                                                                         │
│ register/unregister/kick ─► /tmp/lifecycle.sock (one-way notify)       │
│                                                                         │
│ USE WHEN: online tracking, auditing, room lifecycle management          │
└─────────────────────────────────────────────────────────────────────────┘
```

## Scenario Files

| File | Mode | Description |
|------|------|-------------|
| [`shared_auth.py`](shared_auth.py) | Bidirectional | Auth filter + packet logger — every packet goes through both |
| [`directional_enrich.py`](directional_enrich.py) | Directional | pre_route validates + post_route enriches per user |
| [`lifecycle_alert.py`](lifecycle_alert.py) | Control-plane | Monitor online users, alert on anomalies |

Each file is a complete reference implementation with inline comments.

## Quick Run

```bash
# === Scenario 1: Bidirectional (shared chain) ===
# Terminal 1: auth + log processor
python3 examples/interceptors/scenarios/shared_auth.py --tcp 127.0.0.1:9000
# Terminal 2: gateway
./gateway --intercept-tcp 127.0.0.1:9000

# === Scenario 2: Directional (pre ≠ post) ===
# Terminal 1: pre_route processor (auth)
python3 examples/interceptors/scenarios/directional_enrich.py --mode pre --tcp 127.0.0.1:9001
# Terminal 2: post_route processor (AI enricher)  
python3 examples/interceptors/scenarios/directional_enrich.py --mode post --tcp 127.0.0.1:9002
# Terminal 3: gateway
./gateway --intercept-pre-tcp 127.0.0.1:9001 --intercept-post-tcp 127.0.0.1:9002

# === Scenario 3: Control-plane ===
# Terminal 1: lifecycle monitor with alerting
python3 examples/interceptors/scenarios/lifecycle_alert.py --tcp 127.0.0.1:9003
# Terminal 2: gateway
./gateway --lifecycle-tcp 127.0.0.1:9003
```

## When to Use What

### Bidirectional (shared chain)

Use when the processing is **independent of direction**. The external process
can't distinguish pre_route from post_route — it treats all packets the same.

| Scenario | Why shared? |
|----------|-------------|
| **Auth filter** | Same allow/deny rules for ingress and egress |
| **Format normalization** | Normalize all packets to a standard format |
| **Audit logging** | Log ALL traffic regardless of direction |
| **Data validation** | Reject malformed packets at any point |
| **Rate limiting** | Count and throttle per room regardless of direction |

### Directional (pre ≠ post)

Use when **ingress and egress need different logic**. pre_route sees the packet
once, post_route sees it once per delivery target.

| Scenario | pre_route does... | post_route does... |
|----------|-------------------|-------------------|
| **AI inference** | Nothing (pass through) | Enrich with predictions per user |
| **Content filtering** | Reject adult/unwanted content | — |
| **Per-user format** | Normalize to internal format | Adapt format per client (mobile vs desktop) |
| **Access control** | Check sender permissions | Filter content per recipient |
| **Multi-tenant** | Validate tenant ID | Strip cross-tenant data |

### Control-plane (lifecycle)

Use for **connection-level** awareness, not per-packet processing.

| Scenario | Description |
|----------|-------------|
| **Online dashboard** | Show who's in which room in real time |
| **Room auto-cleanup** | Destroy idle rooms after N minutes empty |
| **Capacity alerting** | Alert when room exceeds max users |
| **Audit trail** | Record who joined/left and when |
| **Fraud detection** | Detect abnormal join/leave patterns (bot detection) |
