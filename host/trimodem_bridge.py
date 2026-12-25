#!/usr/bin/env python3
"""
NOEMA TriModem Host Bridge
Connects to ESP32-S3-Zero + E22 TriModem over USB Serial KISS and:
  - Slot 0 (0x00): bridges raw KISS frames to a local TCP KISS server (for Reticulum KISSInterface)
  - Slot 1 (0x10): logs/decodes Meshtastic RU 868 LongFast Slot 2 (869.075 MHz)
  - Slot 2 (0x20): logs MeshCore (868.825 MHz, BW 62.5, SF7, CR7)
"""

import argparse
import os
import socket
import sys
import threading
import time

try:
    import serial
except ImportError:
    print("Install pyserial: pip install pyserial", file=sys.stderr)
    sys.exit(1)

FEND = 0xC0
FESC = 0xDB
TFEND = 0xDC
TFESC = 0xDD

SLOTS = {
    0: "Reticulum (867.500 SF8 BW125)",
    1: "Meshtastic (869.075 SF11 BW250)",
    2: "MeshCore (868.825 SF7 BW62.5)",
}


def kiss_encode(cmd: int, payload: bytes) -> bytes:
    out = bytearray([FEND])
    for b in bytes([cmd]) + payload:
        if b == FEND:
            out.extend((FESC, TFEND))
        elif b == FESC:
            out.extend((FESC, TFESC))
        else:
            out.append(b)
    out.append(FEND)
    return bytes(out)


def kiss_decode_stream():
    in_frame = False
    esc = False
    buf = bytearray()
    while True:
        chunk = yield
        for b in chunk:
            if b == FEND:
                if in_frame and len(buf) > 0:
                    yield bytes(buf)
                in_frame = True
                esc = False
                buf.clear()
            elif in_frame:
                if esc:
                    buf.append(FEND if b == TFEND else (FESC if b == TFESC else b))
                    esc = False
                elif b == FESC:
                    esc = True
                else:
                    buf.append(b)


def main():
    ap = argparse.ArgumentParser(description="NOEMA TriModem USB KISS Bridge")
    ap.add_argument("--port", default="/dev/ttyACM0", help="Serial device of ESP32-S3 TriModem")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--tcp-port", type=int, default=7634, help="Local TCP KISS port for Reticulum")
    args = ap.parse_args()

    ser = serial.Serial(args.port, args.baud, timeout=0.1)
    clients = []
    clients_lock = threading.Lock()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.tcp_port))
    srv.listen(4)
    print(f"[TriModem] Serial={args.port} | Reticulum TCP KISS=127.0.0.1:{args.tcp_port}")

    def accept_loop():
        while True:
            conn, addr = srv.accept()
            with clients_lock:
                clients.append(conn)
            threading.Thread(target=tcp_to_serial, args=(conn,), daemon=True).start()

    def tcp_to_serial(conn: socket.socket):
        in_f, esc, buf = False, False, bytearray()
        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                for b in data:
                    if b == FEND:
                        if in_f and buf:
                            if buf[0] == 0x00 and len(buf) > 1:
                                ser.write(kiss_encode(0x00, bytes(buf[1:])))
                        in_f, esc = True, False
                        buf.clear()
                    elif in_f:
                        if esc:
                            buf.append(FEND if b == TFEND else (FESC if b == TFESC else b))
                            esc = False
                        elif b == FESC:
                            esc = True
                        else:
                            buf.append(b)
        finally:
            with clients_lock:
                if conn in clients:
                    clients.remove(conn)
            conn.close()

    threading.Thread(target=accept_loop, daemon=True).start()

    in_f, esc, buf = False, False, bytearray()
    while True:
        data = ser.read(256)
        if not data:
            continue
        for b in data:
            if b == FEND:
                if in_f and buf:
                    cmd = buf[0]
                    payload = bytes(buf[1:])
                    if cmd == 0x00 and payload:
                        pkt = kiss_encode(0x00, payload)
                        with clients_lock:
                            for c in list(clients):
                                try:
                                    c.sendall(pkt)
                                except Exception:
                                    pass
                    elif cmd == 0x09 and len(payload) >= 4:
                        slot = payload[0]
                        rssi = int.from_bytes(payload[1:3], "big", signed=True)
                        snr = int.from_bytes(payload[3:4], "big", signed=True)
                        raw = payload[4:]
                        print(f"[RX] {SLOTS.get(slot, slot)} | RSSI={rssi} dBm SNR={snr} dB | {len(raw)}B | {raw.hex()[:64]}")
                in_f, esc = True, False
                buf.clear()
            elif in_f:
                if esc:
                    buf.append(FEND if b == TFEND else (FESC if b == TFESC else b))
                    esc = False
                elif b == FESC:
                    esc = True
                else:
                    buf.append(b)


if __name__ == "__main__":
    main()
