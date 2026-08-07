"""
protocol.py — Shared wire-protocol helpers for ws_gateway interceptor examples.

All interceptor backends (Unix socket, TCP, subprocess stdin/stdout) use the
same length-prefixed binary protocol.

Protocol:
  Request:  [4 bytes BE total_len][24 bytes header][N bytes payload]
  Response: [4 bytes BE total_len][24 bytes header][N bytes payload]
            → write 0 len to drop the packet

Header layout (24 bytes, big-endian):
  Offset: 0      1        2        3        4         10        18         22   24
         +------+--------+--------+--------+---------+---------+----------+------+
         |Ver(1)|PktTy(1)|TgtTy(1)|Resv(1) |RoomID(6)|UserID(8)|Seq(4,BE) |Len(2,BE)|
         +------+--------+--------+--------+---------+---------+----------+------+
"""

import os
import struct
import sys
from typing import Optional, Tuple

# ---- constants --------------------------------------------------------------

HEADER_LEN = 24
ROOM_ID_LEN = 6
USER_ID_LEN = 8

# packet types
PKT_RAW_MOTION = 0x01
PKT_AI_EVENT = 0x02
PKT_SYSTEM_CMD = 0x03
PKT_HEARTBEAT = 0x04

PKT_NAMES: dict[int, str] = {
    PKT_RAW_MOTION: "RawMotion",
    PKT_AI_EVENT: "AiEvent",
    PKT_SYSTEM_CMD: "SystemCmd",
    PKT_HEARTBEAT: "Heartbeat",
}

# target types
TGT_BROADCAST = 0x01
TGT_UNICAST = 0x02

TGT_NAMES: dict[int, str] = {
    TGT_BROADCAST: "Broadcast",
    TGT_UNICAST: "Unicast",
}

# protocol version
PROTOCOL_VERSION = 0x02


# ---- header decode/encode --------------------------------------------------

def decode_header(data: bytes) -> dict:
    """Parse a 24-byte header into a dict. Does NOT inspect payload."""
    if len(data) < HEADER_LEN:
        raise ValueError(f"packet too short: {len(data)} < {HEADER_LEN}")

    version, pkt_type, tgt_type, reserved = struct.unpack_from("!BBBB", data, 0)
    room_id = data[4:10].rstrip(b"\x00").decode("ascii")
    user_id = data[10:18].rstrip(b"\x00").decode("ascii")
    seq = struct.unpack_from("!I", data, 18)[0]
    payload_len = struct.unpack_from("!H", data, 22)[0]

    return {
        "version": version,
        "pkt_type": pkt_type,
        "pkt_type_name": PKT_NAMES.get(pkt_type, f"Unknown(0x{pkt_type:02X})"),
        "tgt_type": tgt_type,
        "tgt_type_name": TGT_NAMES.get(tgt_type, f"Unknown(0x{tgt_type:02X})"),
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
    version: int = PROTOCOL_VERSION,
) -> bytes:
    """Encode a 24-byte header from fields."""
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


def decode_packet(wire: bytes) -> Tuple[dict, bytes]:
    """Decode a full wire-format packet → (header_dict, payload_bytes)."""
    hdr = decode_header(wire[:HEADER_LEN])
    payload = wire[HEADER_LEN:]
    return hdr, payload


def encode_packet(
    pkt_type: int,
    tgt_type: int,
    room_id: str,
    user_id: str,
    seq: int,
    payload: bytes,
    version: int = PROTOCOL_VERSION,
) -> bytes:
    """Encode a full wire-format packet from fields."""
    header = encode_header(pkt_type, tgt_type, room_id, user_id, seq, len(payload), version)
    return header + payload


def replace_payload(original_wire: bytes, new_payload: bytes) -> bytes:
    """Replace the payload in a wire-format packet, updating the length field."""
    if len(original_wire) < HEADER_LEN:
        raise ValueError("packet too short")
    new_len = len(new_payload)
    if new_len > 0xFFFF:
        raise ValueError("payload too large (max 65535 bytes)")
    # Replace bytes 22-23 (length field) with new payload length
    result = bytearray(original_wire)
    result[22:24] = struct.pack("!H", new_len)
    return bytes(result[:HEADER_LEN]) + new_payload


# ---- server runners --------------------------------------------------------

def run_stdin_loop(process_fn):
    """Read packets from stdin, write responses to stdout.

    process_fn(wire: bytes) -> bytes | None
        Return bytes to pass through, None to drop.
    """
    while True:
        packet = read_packet(sys.stdin.buffer)
        if packet is None:
            break
        if packet == b"":
            continue

        result = process_fn(packet)

        if result is None:
            write_drop(sys.stdout.buffer)
        else:
            write_packet(sys.stdout.buffer, result)


def run_tcp_server(addr: str, process_fn):
    """Listen on a TCP port, handle each connection.

    process_fn(wire: bytes) -> bytes | None
    """
    import signal
    import socket

    host, port = addr.rsplit(":", 1)
    port = int(port)

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, port))
    server.listen(128)
    print(f"[listen] TCP {host}:{port}", file=sys.stderr)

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
            stream = conn.makefile("rwb")
            while True:
                packet = read_packet(stream)
                if packet is None:
                    break
                if packet == b"":
                    continue
                result = process_fn(packet)
                if result is None:
                    write_drop(stream)
                else:
                    write_packet(stream, result)
        except Exception as e:
            print(f"[error] {addr}: {e}", file=sys.stderr)
        finally:
            conn.close()
            print(f"[disconnect] {addr}", file=sys.stderr)

    server.close()
    print("[shutdown] TCP server stopped", file=sys.stderr)


def run_unix_server(path: str, process_fn):
    """Listen on a Unix-domain socket, handle each connection.

    process_fn(wire: bytes) -> bytes | None
    """
    import signal
    import socket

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
            stream = conn.makefile("rwb")
            while True:
                packet = read_packet(stream)
                if packet is None:
                    break
                if packet == b"":
                    continue
                result = process_fn(packet)
                if result is None:
                    write_drop(stream)
                else:
                    write_packet(stream, result)
        except Exception as e:
            print(f"[error] unix: {e}", file=sys.stderr)
        finally:
            conn.close()
            print(f"[disconnect] unix client", file=sys.stderr)

    server.close()
    os.unlink(path)
    print("[shutdown] Unix server stopped", file=sys.stderr)


def server_main(args, process_fn):
    """Dispatch to the correct server mode based on CLI args.

    args should have .tcp and .unix attributes (argparse namespace).
    """
    if args.tcp:
        run_tcp_server(args.tcp, process_fn)
    elif args.unix:
        run_unix_server(args.unix, process_fn)
    else:
        run_stdin_loop(process_fn)


# ---- I/O helpers -----------------------------------------------------------

def read_exact(stream, n: int) -> bytes:
    """Read exactly n bytes from a stream."""
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise EOFError(f"expected {n} bytes, got {len(buf)}")
        buf += chunk
    return buf


def read_packet(stream) -> Optional[bytes]:
    """Read one length-prefixed packet from a stream.  Returns None on EOF."""
    try:
        len_buf = read_exact(stream, 4)
    except EOFError:
        return None
    total_len = struct.unpack("!I", len_buf)[0]
    if total_len == 0:
        return b""  # empty packet (shouldn't happen, but be tolerant)
    return read_exact(stream, total_len)


def write_packet(stream, wire: bytes):
    """Write one length-prefixed packet to a stream."""
    stream.write(struct.pack("!I", len(wire)))
    stream.write(wire)
    stream.flush()


def write_drop(stream):
    """Write a zero-length response to signal packet drop."""
    stream.write(struct.pack("!I", 0))
    stream.flush()
