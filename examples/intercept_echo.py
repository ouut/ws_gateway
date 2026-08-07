#!/usr/bin/env python3
"""
intercept_echo.py — Reference external processor for ws_gateway.

Implements the length-prefixed wire protocol expected by
SubprocessInterceptor, UnixSocketInterceptor, and TcpInterceptor.

Protocol (over stdin/stdout or socket):
  Request:  [4 bytes BE total_len][24 bytes header][N bytes payload]
  Response: [4 bytes BE total_len][24 bytes header][N bytes payload]

Run modes:
  # Subprocess (connected via stdin/stdout):
  python3 intercept_echo.py

  # TCP server (connect with --intercept-tcp 127.0.0.1:9000):
  python3 intercept_echo.py --tcp 127.0.0.1:9000

  # Unix socket server (connect with --intercept-socket /tmp/gw.sock):
  python3 intercept_echo.py --unix /tmp/gw.sock

Behaviour:
  - Echo mode (default): returns packets unchanged.
  - Drop mode (--drop type=Heartbeat): returns zero-length response to drop.
  - Transform mode (--transform): modifies AiEvent payloads as a demo.
"""

import argparse
import os
import signal
import socket
import struct
import sys

# ---- constants (mirrors gateway-protocol) ----------------------------------

HEADER_LEN = 24
ROOM_ID_LEN = 6
USER_ID_LEN = 8

PKT_RAW_MOTION = 0x01
PKT_AI_EVENT = 0x02
PKT_SYSTEM_CMD = 0x03
PKT_HEARTBEAT = 0x04

PKT_NAMES = {
    PKT_RAW_MOTION: "RawMotion",
    PKT_AI_EVENT: "AiEvent",
    PKT_SYSTEM_CMD: "SystemCmd",
    PKT_HEARTBEAT: "Heartbeat",
}

TGT_BROADCAST = 0x01
TGT_UNICAST = 0x02


# ---- header helpers --------------------------------------------------------

def decode_header(data: bytes) -> dict:
    """Parse the 24-byte header, return a dict (does NOT decode payload)."""
    if len(data) < HEADER_LEN:
        raise ValueError(f"packet too short: {len(data)} < {HEADER_LEN}")
    version = data[0]
    pkt_type = data[1]
    tgt_type = data[2]
    reserved = data[3]
    room_id = data[4:10].rstrip(b"\x00").decode("ascii")
    user_id = data[10:18].rstrip(b"\x00").decode("ascii")
    seq = int.from_bytes(data[18:22], "big")
    payload_len = int.from_bytes(data[22:24], "big")
    return {
        "version": version,
        "pkt_type": pkt_type,
        "pkt_type_name": PKT_NAMES.get(pkt_type, f"Unknown(0x{pkt_type:02X})"),
        "tgt_type": tgt_type,
        "tgt_type_name": "Broadcast" if tgt_type == TGT_BROADCAST else "Unicast",
        "reserved": reserved,
        "room_id": room_id,
        "user_id": user_id,
        "seq": seq,
        "payload_len": payload_len,
    }


def encode_header(
    pkt_type: int,
    tgt_type: int,
    room_id: str,
    user_id: str,
    seq: int,
    payload_len: int,
    version: int = 0x02,
) -> bytes:
    """Encode a 24-byte header (big-endian)."""
    room_bytes = room_id.encode("ascii").ljust(ROOM_ID_LEN, b"\x00")[:ROOM_ID_LEN]
    user_bytes = user_id.encode("ascii").ljust(USER_ID_LEN, b"\x00")[:USER_ID_LEN]
    return struct.pack(
        "!BBBB6s8sIH",
        version,
        pkt_type,
        tgt_type,
        0,  # reserved
        room_bytes,
        user_bytes,
        seq,
        payload_len,
    )


# ---- packet processing -----------------------------------------------------

def process_packet(wire_bytes: bytes, args) -> bytes | None:
    """Process a single wire-format packet.  Return None to drop."""
    hdr = decode_header(wire_bytes[:HEADER_LEN])
    payload = wire_bytes[HEADER_LEN:]

    pkt_name = hdr["pkt_type_name"]
    tgt_name = hdr["tgt_type_name"]
    room = hdr["room_id"]
    user = hdr["user_id"]
    seq = hdr["seq"]

    # -- drop filter ---------------------------------------------------------
    if args.drop:
        drop_type = args.drop.split("=", 1)
        if len(drop_type) == 2 and drop_type[0] == "type":
            if pkt_name == drop_type[1]:
                print(f"[drop] {pkt_name} {tgt_name} room={room} user={user} seq={seq}",
                      file=sys.stderr)
                return None  # return zero-length → gateway drops

    # -- transform demo ------------------------------------------------------
    if args.transform and hdr["pkt_type"] == PKT_AI_EVENT:
        # Example: append a tag byte to show we processed it.
        new_payload = payload + b"\xff"
        print(f"[transform] AiEvent {tgt_name} room={room} user={user} "
              f"seq={seq} payload={len(payload)}→{len(new_payload)}B",
              file=sys.stderr)
        new_header = encode_header(
            hdr["pkt_type"], hdr["tgt_type"],
            room, user, seq, len(new_payload), hdr["version"],
        )
        return new_header + new_payload

    # -- echo (pass-through) -------------------------------------------------
    print(f"[echo] {pkt_name} {tgt_name} room={room} user={user} seq={seq} "
          f"payload={len(payload)}B", file=sys.stderr)
    return wire_bytes


def read_exact(stream, n: int) -> bytes:
    """Read exactly n bytes from a stream."""
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise EOFError(f"expected {n} bytes, got {len(buf)}")
        buf += chunk
    return buf


def handle_connection(stream, args):
    """Process length-prefixed packets on a single connection."""
    while True:
        try:
            len_buf = read_exact(stream, 4)
        except EOFError:
            break  # client disconnected

        total_len = int.from_bytes(len_buf, "big")

        if total_len == 0:
            continue  # shouldn't happen, but be resilient

        try:
            wire_bytes = read_exact(stream, total_len)
        except EOFError:
            print("[error] truncated packet body", file=sys.stderr)
            break

        result = process_packet(wire_bytes, args)

        if result is None:
            # Drop signal: write zero-length response.
            stream.write(struct.pack("!I", 0))
        else:
            stream.write(struct.pack("!I", len(result)))
            stream.write(result)
        stream.flush()


# ---- server modes ----------------------------------------------------------

def run_stdin(args):
    """Read from stdin, write to stdout — for SubprocessInterceptor."""
    handle_connection(sys.stdin.buffer, args)


def run_tcp_server(args):
    """Listen on a TCP port."""
    host, port = args.tcp.rsplit(":", 1)
    port = int(port)

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, port))
    server.listen(128)
    print(f"[listen] TCP {host}:{port}", file=sys.stderr)

    # Graceful shutdown
    stop = False

    def _handler(sig, frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)
    server.settimeout(1.0)

    while not stop:
        try:
            conn, addr = server.accept()
        except socket.timeout:
            continue
        print(f"[connect] {addr}", file=sys.stderr)
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            handle_connection(conn.makefile("rwb"), args)
        except Exception as e:
            print(f"[error] {addr}: {e}", file=sys.stderr)
        finally:
            conn.close()
            print(f"[disconnect] {addr}", file=sys.stderr)

    server.close()
    print("[shutdown] TCP server stopped", file=sys.stderr)


def run_unix_server(args):
    """Listen on a Unix-domain socket."""
    path = args.unix

    # Clean up stale socket file.
    try:
        os.unlink(path)
    except OSError:
        pass

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(128)
    print(f"[listen] Unix {path}", file=sys.stderr)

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
        print(f"[connect] unix client", file=sys.stderr)
        try:
            handle_connection(conn.makefile("rwb"), args)
        except Exception as e:
            print(f"[error] unix: {e}", file=sys.stderr)
        finally:
            conn.close()
            print(f"[disconnect] unix client", file=sys.stderr)

    server.close()
    os.unlink(path)
    print("[shutdown] Unix server stopped", file=sys.stderr)


# ---- main ------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="ws_gateway external interceptor — reference implementation"
    )
    ap.add_argument("--tcp", help="Run as TCP server (host:port)")
    ap.add_argument("--unix", help="Run as Unix-domain socket server (path)")
    ap.add_argument("--drop", help="Drop packets matching filter, e.g. type=Heartbeat")
    ap.add_argument("--transform", action="store_true",
                    help="Demo transform: tag AiEvent payloads with 0xFF")
    args = ap.parse_args()

    if args.tcp:
        run_tcp_server(args)
    elif args.unix:
        run_unix_server(args)
    else:
        # stdin/stdout mode — for --intercept-cmd
        run_stdin(args)


if __name__ == "__main__":
    main()
