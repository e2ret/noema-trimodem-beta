#!/usr/bin/env python3
"""
NOEMA TriModem Gateway
- Bridges USB KISS (Heltec V3 / E22 TriModem) <-> TCP KISS (:7634) for Reticulum/NomadNet (Slot 0)
- Decodes & transmits Meshtastic (Slot 1, 869.075 MHz) & MeshCore (Slot 2, 868.825 MHz)
- Optional MT <-> MC bridge with loop protection & rate limiting
- Persistent SQLite history, RF signal telemetry (RSSI/SNR), Node directory, and NOEMA Web UI (:8080)
"""
import base64
import csv
import glob
import hashlib
import hmac
import io
import json
import math
import os
import queue
import secrets
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from flask import Flask, Response, jsonify, render_template, request
import serial

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "history.sqlite3"
NODE_ID_PATH = BASE_DIR / "trimodem_node_id.txt"
NODE_NAME_PATH = BASE_DIR / "trimodem_node_name.json"
RADIO_CFG_PATH = BASE_DIR / "trimodem_radio_cfg.json"
SLOTS_CFG_PATH = BASE_DIR / "trimodem_slots.json"

SERIAL_PORT = os.environ.get("TRIMODEM_PORT", "/dev/ttyUSB0")
SERIAL_BAUD = int(os.environ.get("TRIMODEM_BAUD", "115200"))
TCP_KISS_PORT = int(os.environ.get("TRIMODEM_KISS_PORT", "7634"))
WEB_PORT = int(os.environ.get("TRIMODEM_WEB_PORT", "8080"))

FEND = 0xC0
FESC = 0xDB
TFEND = 0xDC
TFESC = 0xDD

CMD_DATA = 0x00
CMD_SLOT1_DATA = 0x10
CMD_SLOT2_DATA = 0x20
CMD_META_RX = 0x09
CMD_SLOT_MASK = 0x0A
CMD_SET_SLOT = 0x0B

DEFAULT_SLOTS = {
    0: {"name": "Reticulum", "short": "RNS", "freq_mhz": 867.500, "bw_khz": 125.0, "sf": 8, "cr": 8, "sync": 0x12, "power": 22, "freq": "867.500", "params": "SF8 BW125"},
    1: {"name": "Meshtastic", "short": "MT", "freq_mhz": 869.075, "bw_khz": 250.0, "sf": 11, "cr": 5, "sync": 0x2B, "power": 22, "freq": "869.075", "params": "SF11 BW250"},
    2: {"name": "MeshCore", "short": "MC", "freq_mhz": 868.825, "bw_khz": 62.5, "sf": 7, "cr": 7, "sync": 0x12, "power": 22, "freq": "868.825", "params": "SF7 BW62.5"},
}
SLOTS = {k: dict(v) for k, v in DEFAULT_SLOTS.items()}


def _load_slots_cfg():
    try:
        if SLOTS_CFG_PATH.exists():
            raw = json.loads(SLOTS_CFG_PATH.read_text(encoding="utf-8"))
            for k_str, item in raw.items():
                idx = int(k_str)
                if idx in SLOTS and isinstance(item, dict):
                    fmhz = float(item.get("freq_mhz", SLOTS[idx]["freq_mhz"]))
                    bw = float(item.get("bw_khz", SLOTS[idx]["bw_khz"]))
                    sf = int(item.get("sf", SLOTS[idx]["sf"]))
                    cr = int(item.get("cr", SLOTS[idx]["cr"]))
                    sw = int(item.get("sync", SLOTS[idx]["sync"]))
                    pwr = int(item.get("power", SLOTS[idx]["power"]))
                    if 400.0 <= fmhz <= 930.0 and 7.8 <= bw <= 500.0 and 6 <= sf <= 12 and 5 <= cr <= 8:
                        SLOTS[idx].update({
                            "freq_mhz": round(fmhz, 3), "bw_khz": bw, "sf": sf, "cr": cr,
                            "sync": sw & 0xFF, "power": max(2, min(22, pwr)),
                            "freq": f"{fmhz:.3f}", "params": f"SF{sf} BW{bw:g}",
                        })
    except Exception:
        pass


_load_slots_cfg()


def _push_slots_to_modem():
    for idx, s in SLOTS.items():
        freq_khz = int(round(s["freq_mhz"] * 1000))
        bw_100 = int(round(s["bw_khz"] * 10))
        payload = struct.pack("<BIHBBBb", idx, freq_khz, bw_100, s["sf"], s["cr"], s["sync"], s["power"])
        _send_serial_frame(CMD_SET_SLOT, payload)
    _send_serial_frame(CMD_SLOT_MASK, bytes([_slot_mask]))

# Meshtastic default LongFast PSK (AQ==)
_MT_PSK_B64 = "AQ=="
_MT_DEFAULT_KEY = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")
_MT_DEFAULT_CHAN_HASH = 8

# MeshCore public channel key (#public) + optional hashtag channels
_MC_PSK_HEX = "8b3387e9c5cdea6ac9e5edbaa115cd72"
_MC_PUBLIC_KEY = bytes.fromhex(_MC_PSK_HEX)
_MC_PUBLIC_HASH = hashlib.sha256(_MC_PUBLIC_KEY).digest()[0]
_MC_HASHTAGS = ""
_MC_EXTRA_KEYS = []


def _apply_radio_cfg(mt_psk_b64: str, mt_chan_hash: int, mc_psk_hex: str, mc_hashtags: str = ""):
    global _MT_PSK_B64, _MT_DEFAULT_KEY, _MT_DEFAULT_CHAN_HASH, _MC_PSK_HEX, _MC_PUBLIC_KEY, _MC_PUBLIC_HASH, _MC_HASHTAGS, _MC_EXTRA_KEYS
    b64 = (mt_psk_b64 or "AQ==").strip()
    raw_mt = base64.b64decode(b64)
    if b64 == "AQ==" or raw_mt == b"\x01":
        mt_key = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")
    elif len(raw_mt) in (16, 32):
        mt_key = raw_mt[:16]
    else:
        raise ValueError("Meshtastic PSK must be AQ== or 16/32-byte base64")
    ch_hash = int(mt_chan_hash)
    if not (0 <= ch_hash <= 255):
        raise ValueError("Channel hash must be 0..255")
    mc_clean = "".join(c for c in (mc_psk_hex or "").lower() if c in "0123456789abcdef")
    if len(mc_clean) != 32:
        raise ValueError("MeshCore channel key must be 32 hex chars")
    extra_keys = []
    norm_tags = []
    for raw_tag in (mc_hashtags or "").replace(";", ",").split(","):
        t = raw_tag.strip()
        if not t:
            continue
        if not t.startswith("#"):
            t = "#" + t
        key = hashlib.sha256(t.encode("utf-8")).digest()[:16]
        ch = hashlib.sha256(key).digest()[0]
        extra_keys.append((ch, key, t))
        norm_tags.append(t)
    _MT_PSK_B64 = b64
    _MT_DEFAULT_KEY = mt_key
    _MT_DEFAULT_CHAN_HASH = ch_hash
    _MC_PSK_HEX = mc_clean
    _MC_PUBLIC_KEY = bytes.fromhex(mc_clean)
    _MC_PUBLIC_HASH = hashlib.sha256(_MC_PUBLIC_KEY).digest()[0]
    _MC_HASHTAGS = ", ".join(norm_tags)
    _MC_EXTRA_KEYS = extra_keys


try:
    if RADIO_CFG_PATH.exists():
        _rc = json.loads(RADIO_CFG_PATH.read_text(encoding="utf-8"))
        _apply_radio_cfg(
            _rc.get("mt_psk_b64", "AQ=="),
            _rc.get("mt_chan_hash", 8),
            _rc.get("mc_psk_hex", _MC_PSK_HEX),
            _rc.get("mc_hashtags", ""),
        )
except Exception:
    pass

RELAY_MARK = "[NOEMA "
RELAY_INTERVAL_SEC = 5.0
SIGNAL_WINDOW_SEC = 300.0

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True

_state_lock = threading.RLock()
_started_mono = time.monotonic()
_serial_conn = None
_serial_connected = False
_serial_error = ""
_flashing = False
_slot_mask = 0x07
_serial_tx_lock = threading.Lock()
_tcp_clients = []
_tcp_lock = threading.Lock()

_air_log = deque(maxlen=200)
_chat_log = deque(maxlen=200)
_relay_log = deque(maxlen=150)
_signals = {p: deque(maxlen=300) for p in ("RNS", "MT", "MC")}
_traffic = deque(maxlen=3600)
_nodes = {}  # (net, node_id) -> dict
_stats = {
    "rns_rx": 0, "rns_tx": 0,
    "mt_rx": 0, "mt_tx": 0,
    "mc_rx": 0, "mc_tx": 0,
    "relayed": 0, "blocked": 0,
}

_bridge_enabled = False
_last_relay_ts = 0.0
_seen_relay = {}
_reviews = {}
_receipts = {}
_send_queue = queue.Queue(maxsize=32)

_rns_ready = False
_our_lxmf_addr = ""
_lxmf_router = None
_lxmf_dest = None
_lxmf_peers = {}  # hash_hex -> {"hash": str, "name": str, "mono": float}
LXMF_ID_PATH = BASE_DIR / "lxmf_identity"
LXMF_STORAGE = BASE_DIR / "lxmf_storage"


def _get_or_create_node_num() -> int:
    try:
        if NODE_ID_PATH.exists():
            val = int(NODE_ID_PATH.read_text().strip(), 16)
            if 1 <= val <= 0xFFFFFFFE:
                return val
    except Exception:
        pass
    val = (secrets.randbits(31) | 0x10000000) & 0xFFFFFFFE
    try:
        NODE_ID_PATH.write_text(f"{val:08x}\n")
    except Exception:
        pass
    return val


OUR_MT_NUM = _get_or_create_node_num()
OUR_MT_HEX = f"!{OUR_MT_NUM:08x}"


def _load_node_name():
    try:
        if NODE_NAME_PATH.exists():
            d = json.loads(NODE_NAME_PATH.read_text(encoding="utf-8"))
            name = str(d.get("name", "")).strip()[:24]
            short = str(d.get("short", "")).strip()[:4]
            if name:
                return name, short or name[:4].upper()
    except Exception:
        pass
    return "NOEMA TriModem", "NOEM"


_node_name, _node_short = _load_node_name()


def _init_db():
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "ts TEXT, kind TEXT, net TEXT, sender TEXT, text TEXT, rssi INTEGER, snr REAL)"
    )
    conn.commit()
    return conn


_db = _init_db()


def _db_insert(ts: str, kind: str, net: str, sender: str, text: str, rssi=None, snr=None):
    try:
        with _state_lock:
            _db.execute(
                "INSERT INTO events(ts, kind, net, sender, text, rssi, snr) VALUES (?,?,?,?,?,?,?)",
                (ts, kind, net, sender, text, rssi, snr),
            )
            _db.commit()
    except sqlite3.Error:
        pass


def _log_relay(kind: str, text: str):
    row = {"ts": time.strftime("%H:%M:%S"), "kind": kind, "text": text}
    with _state_lock:
        _relay_log.append(row)
    if kind.startswith(("RNS", "ERROR", "SYSTEM")):
        print(f"[{kind}] {text}", flush=True)


def _record_signal(net: str, rssi, snr):
    if rssi is None and snr is None:
        return
    now = time.monotonic()
    item = {"t": now}
    if isinstance(rssi, (int, float)) and math.isfinite(rssi) and -200 < rssi < 50:
        item["rssi"] = int(rssi)
    if isinstance(snr, (int, float)) and math.isfinite(snr) and -50 < snr < 50:
        item["snr"] = round(float(snr), 1)
    if len(item) > 1:
        with _state_lock:
            _signals[net].append(item)


def _upsert_node(net: str, node_id: str, rssi=None, snr=None, **fields):
    now = time.monotonic()
    key = (net, node_id)
    with _state_lock:
        prev = _nodes.get(key, {
            "net": net, "id": node_id, "name": node_id, "short": "",
            "hw": "", "lat": None, "lon": None, "alt": None,
            "battery": None, "voltage": None, "count": 0,
            "rssi": None, "snr": None, "last": "", "mono": now,
        })
        prev["count"] += 1
        prev["last"] = time.strftime("%H:%M:%S")
        prev["mono"] = now
        if rssi is not None:
            prev["rssi"] = rssi
        if snr is not None:
            prev["snr"] = snr
        for k, v in fields.items():
            if v is not None and v != "":
                prev[k] = v
        _nodes[key] = prev
        if len(_nodes) > 500:
            oldest = min(_nodes.items(), key=lambda kv: kv[1]["mono"])[0]
            _nodes.pop(oldest, None)


# ---- Protobuf helpers ----

def _pb_parse(buf: bytes) -> dict:
    fields = {}
    i = 0
    n = len(buf)
    while i < n:
        tag = 0
        shift = 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        fnum = tag >> 3
        wtype = tag & 0x07
        if wtype == 0:  # varint
            val = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            fields[fnum] = val
        elif wtype == 2:  # length-delimited
            length = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            fields[fnum] = buf[i:i + length]
            i += length
        elif wtype == 5:  # 32-bit
            fields[fnum] = buf[i:i + 4]
            i += 4
        elif wtype == 1:  # 64-bit
            fields[fnum] = buf[i:i + 8]
            i += 8
        else:
            break
    return fields


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    n &= 0xFFFFFFFFFFFFFFFF
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_bytes(fnum: int, data: bytes) -> bytes:
    return _pb_varint((fnum << 3) | 2) + _pb_varint(len(data)) + data


def _pb_int(fnum: int, val: int) -> bytes:
    return _pb_varint((fnum << 3) | 0) + _pb_varint(val)


def _s32(val) -> int:
    if isinstance(val, bytes) and len(val) == 4:
        return struct.unpack("<i", val)[0]
    if isinstance(val, int):
        return val - 0x100000000 if val >= 0x80000000 else val
    return 0


def _f32(val):
    if isinstance(val, bytes) and len(val) == 4:
        v = struct.unpack("<f", val)[0]
        return v if math.isfinite(v) else None
    return None


# ---- Meshtastic Codec ----

def decode_meshtastic(raw: bytes) -> dict:
    if len(raw) < 16:
        return {"ok": False, "reason": "short"}
    to_id, from_id, pkt_id, flags, chan_hash, _nh, _rn = struct.unpack("<IIIBBBB", raw[:16])
    from_hex = f"!{from_id:08x}"
    to_hex = "broadcast" if to_id == 0xFFFFFFFF else f"!{to_id:08x}"
    nonce = struct.pack("<QII", pkt_id, from_id, 0)
    enc = raw[16:]
    try:
        dec = Cipher(algorithms.AES(_MT_DEFAULT_KEY), modes.CTR(nonce)).decryptor()
        plain = dec.update(enc) + dec.finalize()
        f = _pb_parse(plain)
        portnum = f.get(1)
        payload = f.get(2, b"")
        if not isinstance(portnum, int) or portnum <= 0 or portnum > 512:
            return {"ok": True, "from": from_hex, "to": to_hex, "pkt_id": pkt_id,
                    "chan": chan_hash, "port": None, "kind": "encrypted",
                    "body": f"🔒 Закрытый канал Meshtastic (ch={chan_hash}, {len(enc)}B)"}

        with _state_lock:
            known = _nodes.get(("MT", from_hex), {})
            sender_name = known.get("name") or from_hex

        if portnum == 1:  # TEXT_MESSAGE_APP
            body = payload.decode("utf-8", errors="replace")
            return {"ok": True, "from": from_hex, "sender": sender_name, "to": to_hex,
                    "pkt_id": pkt_id, "chan": chan_hash, "port": 1, "kind": "text", "body": body}

        if portnum == 3:  # POSITION_APP
            pf = _pb_parse(payload)
            lat = _s32(pf[1]) * 1e-7 if 1 in pf else None
            lon = _s32(pf[2]) * 1e-7 if 2 in pf else None
            alt = _s32(pf[3]) if 3 in pf else None
            if lat is not None and lon is not None and (-90 <= lat <= 90) and (-180 <= lon <= 180):
                _upsert_node("MT", from_hex, lat=round(lat, 5), lon=round(lon, 5), alt=alt)
                alt_s = f" ({alt}m)" if alt is not None else ""
                body = f"📍 {lat:.5f}, {lon:.5f}{alt_s}"
            else:
                body = f"📍 Position ({len(payload)}B)"
            return {"ok": True, "from": from_hex, "sender": sender_name, "to": to_hex,
                    "pkt_id": pkt_id, "chan": chan_hash, "port": 3, "kind": "position", "body": body}

        if portnum == 4:  # NODEINFO_APP
            uf = _pb_parse(payload)
            long_name = uf.get(2, b"").decode("utf-8", errors="replace").strip() if isinstance(uf.get(2), bytes) else ""
            short_name = uf.get(3, b"").decode("utf-8", errors="replace").strip() if isinstance(uf.get(3), bytes) else ""
            hw = str(uf.get(5, "")) if 5 in uf else ""
            _upsert_node("MT", from_hex, name=long_name or from_hex, short=short_name, hw=hw)
            label = f"{long_name} [{short_name}]" if long_name and short_name else (long_name or from_hex)
            return {"ok": True, "from": from_hex, "sender": label, "to": to_hex,
                    "pkt_id": pkt_id, "chan": chan_hash, "port": 4, "kind": "nodeinfo",
                    "body": f"🪪 NodeInfo: {label}"}

        if portnum == 67:  # TELEMETRY_APP
            tf = _pb_parse(payload)
            parts = []
            if isinstance(tf.get(2), bytes):  # device_metrics
                dm = _pb_parse(tf[2])
                bat = dm.get(1)
                volt = _f32(dm.get(2))
                ch_util = _f32(dm.get(3))
                air_tx = _f32(dm.get(4))
                if isinstance(bat, int) and 0 <= bat <= 101:
                    parts.append(f"🔋 {bat}%")
                    _upsert_node("MT", from_hex, battery=bat)
                if volt is not None and 0 < volt < 20:
                    parts.append(f"{volt:.2f}V")
                    _upsert_node("MT", from_hex, voltage=round(volt, 2))
                if ch_util is not None:
                    parts.append(f"ch {ch_util:.1f}%")
                if air_tx is not None:
                    parts.append(f"air {air_tx:.1f}%")
            if isinstance(tf.get(3), bytes):  # environment_metrics
                em = _pb_parse(tf[3])
                temp = _f32(em.get(1))
                hum = _f32(em.get(2))
                if temp is not None:
                    parts.append(f"🌡 {temp:.1f}°C")
                if hum is not None:
                    parts.append(f"💧 {hum:.0f}%")
            body = "📊 " + (" · ".join(parts) if parts else f"Telemetry ({len(payload)}B)")
            return {"ok": True, "from": from_hex, "sender": sender_name, "to": to_hex,
                    "pkt_id": pkt_id, "chan": chan_hash, "port": 67, "kind": "telemetry", "body": body}

        port_names = {
            5: "🔁 Маршрутизация",
            6: "⚙️ Админ-пакет",
            8: "📌 Точка на карте",
            32: "↩️ Ответ",
            66: "📶 Тест дальности",
            70: "🛰 Трассировка",
        }
        pname = port_names.get(portnum, f"порт {portnum}")
        return {"ok": True, "from": from_hex, "sender": sender_name, "to": to_hex,
                "pkt_id": pkt_id, "chan": chan_hash, "port": portnum, "kind": f"port_{portnum}",
                "body": f"{pname} ({len(payload)}B)"}
    except Exception as e:
        return {"ok": False, "from": from_hex, "to": to_hex, "reason": str(e)}


def encode_meshtastic_text(text: str) -> bytes:
    pkt_id = secrets.randbits(32) or 1
    data_pb = _pb_int(1, 1) + _pb_bytes(2, text.encode("utf-8"))
    nonce = struct.pack("<QII", pkt_id, OUR_MT_NUM, 0)
    enc = Cipher(algorithms.AES(_MT_DEFAULT_KEY), modes.CTR(nonce)).encryptor()
    cipher_payload = enc.update(data_pb) + enc.finalize()
    # flags: hop_limit=3 (bits 0..2), hop_start=3 (bits 5..7) -> 0x63
    hdr = struct.pack("<IIIBBBB", 0xFFFFFFFF, OUR_MT_NUM, pkt_id, 0x63, _MT_DEFAULT_CHAN_HASH, 0, 0)
    return hdr + cipher_payload


def encode_meshtastic_nodeinfo(long_name: str, short_name: str) -> bytes:
    pkt_id = secrets.randbits(32) or 1
    user_pb = (
        _pb_bytes(1, OUR_MT_HEX.encode("utf-8"))
        + _pb_bytes(2, long_name.encode("utf-8"))
        + _pb_bytes(3, short_name.encode("utf-8"))
        + _pb_int(5, 43)  # HELTEC_V3
    )
    data_pb = _pb_int(1, 4) + _pb_bytes(2, user_pb)  # portnum=4 NODEINFO_APP
    nonce = struct.pack("<QII", pkt_id, OUR_MT_NUM, 0)
    enc = Cipher(algorithms.AES(_MT_DEFAULT_KEY), modes.CTR(nonce)).encryptor()
    cipher_payload = enc.update(data_pb) + enc.finalize()
    hdr = struct.pack("<IIIBBBB", 0xFFFFFFFF, OUR_MT_NUM, pkt_id, 0x63, _MT_DEFAULT_CHAN_HASH, 0, 0)
    return hdr + cipher_payload


# ---- MeshCore Codec ----

_MC_TYPES = {
    0x00: "REQ", 0x01: "RESP", 0x02: "TXT_MSG", 0x03: "ACK",
    0x04: "ADVERT", 0x05: "GRP_TXT", 0x06: "GRP_DATA", 0x07: "ANON_REQ",
    0x08: "PATH", 0x09: "TRACE", 0x0A: "MULTIPART",
}


def decode_meshcore(raw: bytes) -> dict:
    if len(raw) < 3:
        return {"ok": False, "reason": "short"}
    hdr = raw[0]
    route_type = hdr & 0x03
    payload_type = (hdr >> 2) & 0x0F
    off = 1
    if route_type in (0x00, 0x03):  # TRANSPORT_FLOOD / TRANSPORT_DIRECT
        off += 4
    if off >= len(raw):
        return {"ok": False, "reason": "truncated"}
    raw_plen = raw[off]
    hash_bits = (raw_plen >> 6) & 0x03
    hash_size = (hash_bits + 1) if hash_bits < 3 else 1
    path_bytes = (raw_plen & 0x3F) * hash_size
    off += 1 + min(path_bytes, max(0, len(raw) - off - 1))
    payload = raw[off:]
    tname = _MC_TYPES.get(payload_type, f"TYPE_{payload_type}")

    if payload_type == 0x04 and len(payload) >= 101:  # ADVERT
        pub_hex = payload[:8].hex()
        appdata = payload[100:]
        name = ""
        if len(appdata) >= 1:
            flags = appdata[0]
            pos = 1
            if flags & 0x10 and len(appdata) >= pos + 8:  # lat/lon
                pos += 8
            if flags & 0x80 and len(appdata) > pos:  # name
                name = appdata[pos:].decode("utf-8", errors="replace").rstrip("\x00").strip()
        node_id = f"mc:{pub_hex}"
        _upsert_node("MC", node_id, name=name or node_id)
        return {"ok": True, "from": node_id, "sender": name or node_id, "kind": "advert",
                "body": f"📡 Advert: {name or pub_hex}"}

    if payload_type == 0x05 and len(payload) >= 19:  # GRP_TXT
        chan_hash = payload[0]
        mac = payload[1:3]
        cipher_part = payload[3:]
        if len(cipher_part) % 16 == 0:
            for cand_hash, cand_key, cand_tag in [(_MC_PUBLIC_HASH, _MC_PUBLIC_KEY, "")] + _MC_EXTRA_KEYS:
                if chan_hash != cand_hash:
                    continue
                calc_mac = hmac.new(cand_key, cipher_part, hashlib.sha256).digest()[:2]
                if calc_mac == mac:
                    dec = Cipher(algorithms.AES(cand_key), modes.ECB()).decryptor()
                    plain = dec.update(cipher_part) + dec.finalize()
                    if len(plain) > 5:
                        msg_txt = plain[5:].split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                        sender = "MeshCore"
                        body = msg_txt
                        if ": " in msg_txt:
                            cand, rest = msg_txt.split(": ", 1)
                            if 0 < len(cand) <= 32 and rest.strip():
                                sender, body = cand, rest
                        _upsert_node("MC", sender, name=sender)
                        disp_sender = f"{sender} ({cand_tag})" if cand_tag else sender
                        return {"ok": True, "from": sender, "sender": disp_sender, "kind": "text", "body": body}
        return {"ok": True, "from": f"ch:{chan_hash:02x}", "sender": f"Канал 0x{chan_hash:02x}",
                "kind": "encrypted", "body": f"🔒 Закрытый канал MeshCore (0x{chan_hash:02x}, {len(cipher_part)}B)"}

    mc_labels = {
        "ADVERT": "📡 Анонс узла MeshCore",
        "ACK": "✓ Подтверждение MeshCore",
        "TXT_MSG": "🔒 Личное сообщение MeshCore",
        "PATH": "🗺 Путь MeshCore",
        "TRACE": "🛰 Трассировка MeshCore",
        "REQ": "❓ Запрос MeshCore",
        "RESP": "💬 Ответ MeshCore",
    }
    return {"ok": True, "from": "MeshCore", "sender": "MeshCore", "kind": tname.lower(),
            "body": f"{mc_labels.get(tname, tname)} ({len(payload)}B)"}


def encode_meshcore_grp_txt(text: str, sender: str = "NOEMA") -> bytes:
    chan_hash, chan_key = _MC_PUBLIC_HASH, _MC_PUBLIC_KEY
    body = text
    t_strip = text.strip()
    t_low = t_strip.lower()
    for ch, key, tag in _MC_EXTRA_KEYS:
        tl = tag.lower()
        if t_low == tl or t_low.startswith(tl + " ") or t_low.startswith(tl + ":"):
            chan_hash, chan_key = ch, key
            rest = t_strip[len(tag):].lstrip(" :")
            body = rest if rest else tag
            break
    msg = f"{sender}: {body}".encode("utf-8")
    raw_plain = struct.pack("<IB", int(time.time()), 0) + msg
    pad_len = (16 - (len(raw_plain) % 16)) % 16
    if pad_len:
        raw_plain += b"\x00" * pad_len
    enc = Cipher(algorithms.AES(chan_key), modes.ECB()).encryptor()
    cipher_part = enc.update(raw_plain) + enc.finalize()
    mac = hmac.new(chan_key, cipher_part, hashlib.sha256).digest()[:2]
    hdr = (0x05 << 2) | 0x01  # GRP_TXT + FLOOD
    return bytes([hdr, 0, chan_hash]) + mac + cipher_part


# ---- KISS Framing & Serial Worker ----

def _kiss_escape(data: bytes) -> bytes:
    out = bytearray()
    for b in data:
        if b == FEND:
            out.extend([FESC, TFEND])
        elif b == FESC:
            out.extend([FESC, TFESC])
        else:
            out.append(b)
    return bytes(out)


def _send_serial_frame(cmd: int, payload: bytes) -> bool:
    global _serial_conn
    frame = bytes([FEND, cmd]) + _kiss_escape(payload) + bytes([FEND])
    with _serial_tx_lock:
        if not _serial_conn:
            return False
        try:
            _serial_conn.write(frame)
            _serial_conn.flush()
            return True
        except Exception:
            return False


def _broadcast_tcp_kiss(payload: bytes):
    frame = bytes([FEND, CMD_DATA]) + _kiss_escape(payload) + bytes([FEND])
    dead = []
    with _tcp_lock:
        for c in _tcp_clients:
            try:
                c.sendall(frame)
            except Exception:
                dead.append(c)
        for d in dead:
            _tcp_clients.remove(d)
            try:
                d.close()
            except Exception:
                pass


def _maybe_relay(src_net: str, sender: str, text: str, key):
    global _last_relay_ts
    if not _bridge_enabled or RELAY_MARK in text:
        return
    now = time.monotonic()
    with _state_lock:
        for k in list(_seen_relay):
            if now - _seen_relay[k] > 300:
                del _seen_relay[k]
        if key in _seen_relay:
            _stats["blocked"] += 1
            _log_relay("BLOCK", "Duplicate packet ignored")
            return
        _seen_relay[key] = now
        if now - _last_relay_ts < RELAY_INTERVAL_SEC:
            _stats["blocked"] += 1
            _log_relay("BLOCK", "Rate limit active; skipped relay")
            return
        _last_relay_ts = now

    dst = "MC" if src_net == "MT" else "MT"
    relayed_txt = f"{RELAY_MARK}{src_net}] {sender[:20]}: {text}"
    if len(relayed_txt.encode("utf-8")) > 140:
        relayed_txt = relayed_txt.encode("utf-8")[:137].decode("utf-8", "ignore") + "..."
    _send_queue.put((dst, relayed_txt, f"{src_net} → {dst}", None))


def _handle_serial_frame(cmd: int, payload: bytes):
    if cmd == CMD_DATA:
        # RNode air frames have a 1-byte random nibble header (random & 0xF0) before the RNS packet
        if len(payload) > 1:
            _broadcast_tcp_kiss(payload[1:])
        return
    if cmd == CMD_META_RX and len(payload) >= 4:
        slot = payload[0]
        rssi = struct.unpack(">h", payload[1:3])[0]
        snr = struct.unpack("<b", payload[3:4])[0]
        raw = payload[4:]
        ts = time.strftime("%H:%M:%S")
        ts_full = time.strftime("%Y-%m-%d %H:%M:%S")
        sinfo = SLOTS.get(slot, {"name": f"Slot{slot}", "short": f"S{slot}", "freq": "?"})
        net = sinfo["short"]

        with _state_lock:
            _air_log.append({
                "ts": ts, "slot": slot, "proto": sinfo["name"],
                "freq": sinfo["freq"], "rssi": rssi, "snr": snr,
                "len": len(raw), "hex": raw[:32].hex(),
            })
            _traffic.append((time.monotonic(), net, "RX"))

        _record_signal(net, rssi, snr)

        if slot == 0:
            with _state_lock:
                _stats["rns_rx"] += 1
            _upsert_node("RNS", "Reticulum/LoRa", rssi=rssi, snr=snr)
            _db_insert(ts_full, "RNS RX", "RNS", "LoRa", f"Reticulum frame ({len(raw)}B)", rssi, snr)

        elif slot == 1:
            with _state_lock:
                _stats["mt_rx"] += 1
            dec = decode_meshtastic(raw)
            if dec.get("ok"):
                sender = dec.get("sender") or dec.get("from", "?")
                body = dec.get("body", "")
                if dec.get("from") == OUR_MT_HEX:
                    _log_relay("MT ECHO", f"Relayed by mesh (RSSI {rssi} / SNR {snr}): {body}")
                else:
                    _upsert_node("MT", dec.get("from", sender), rssi=rssi, snr=snr)
                    with _state_lock:
                        _chat_log.append({
                            "ts": ts, "proto": "MT", "dir": "RX",
                            "from": sender, "from_id": dec.get("from", ""),
                            "to": dec.get("to", "broadcast"),
                            "kind": dec.get("kind", "text"),
                            "body": body, "rssi": rssi, "snr": snr,
                        })
                    _db_insert(ts_full, "MT RX", "MT", sender, body, rssi, snr)
                    if dec.get("kind") == "text":
                        _log_relay("MT RX", f"{sender}: {body}")
                        _maybe_relay("MT", sender, body, ("MT", dec.get("pkt_id")))

        elif slot == 2:
            with _state_lock:
                _stats["mc_rx"] += 1
            dec = decode_meshcore(raw)
            sender = dec.get("sender") or dec.get("from", "MeshCore")
            body = dec.get("body") or f"raw {len(raw)}B: {raw[:20].hex()}"
            if dec.get("kind") == "text" and sender == _node_name:
                _log_relay("MC ECHO", f"Relayed by mesh (RSSI {rssi} / SNR {snr}): {body}")
            else:
                with _state_lock:
                    _chat_log.append({
                        "ts": ts, "proto": "MC", "dir": "RX",
                        "from": sender, "from_id": dec.get("from", ""),
                        "to": "channel", "kind": dec.get("kind", "raw"),
                        "body": body, "rssi": rssi, "snr": snr,
                    })
                _db_insert(ts_full, "MC RX", "MC", sender, body, rssi, snr)
                if dec.get("kind") == "text":
                    _log_relay("MC RX", f"{sender}: {body}")
                    _maybe_relay("MC", sender, body, ("MC", sender, body))


def _pick_serial_port() -> str:
    env_port = os.environ.get("TRIMODEM_PORT", "").strip()
    if env_port and os.path.exists(env_port):
        return env_port
    candidates = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
    return candidates[0] if candidates else (env_port or "/dev/ttyUSB0")


def _serial_worker():
    global _serial_conn, _serial_connected, _serial_error, SERIAL_PORT
    while True:
        if _flashing:
            time.sleep(0.5)
            continue
        ser = None
        try:
            port = _pick_serial_port()
            SERIAL_PORT = port
            ser = serial.Serial(port, SERIAL_BAUD, timeout=0.1)
            with _serial_tx_lock:
                _serial_conn = ser
            _serial_connected = True
            _serial_error = ""
            _log_relay("SYSTEM", f"Serial connected: {port}")
            _push_slots_to_modem()
            in_frame = False
            esc = False
            buf = bytearray()
            while not _flashing:
                data = ser.read(256)
                if not data:
                    continue
                for b in data:
                    if b == FEND:
                        if in_frame and len(buf) >= 2:
                            _handle_serial_frame(buf[0], bytes(buf[1:]))
                        in_frame = True
                        esc = False
                        buf.clear()
                    elif in_frame:
                        if esc:
                            if b == TFEND:
                                buf.append(FEND)
                            elif b == TFESC:
                                buf.append(FESC)
                            esc = False
                        elif b == FESC:
                            esc = True
                        else:
                            buf.append(b)
        except Exception as e:
            _serial_connected = False
            _serial_error = str(e)
            with _serial_tx_lock:
                _serial_conn = None
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass
            time.sleep(2.0)


def _tx_worker():
    while True:
        item = _send_queue.get()
        dest, text, route, ref = item[:4]
        rns_to = item[4] if len(item) > 4 else ""
        try:
            if ref and ref in _receipts:
                with _state_lock:
                    _receipts[ref]["result"][dest] = "Sending"
            if dest == "MT":
                pkt = encode_meshtastic_text(text)
                ok = _send_serial_frame(CMD_SLOT1_DATA, pkt)
                stat_key = "mt_tx"
                err_msg = "serial disconnected"
            elif dest == "MC":
                pkt = encode_meshcore_grp_txt(text, sender=_node_name)
                ok = _send_serial_frame(CMD_SLOT2_DATA, pkt)
                stat_key = "mc_tx"
                err_msg = "serial disconnected"
            elif dest == "RNS":
                ok, err_msg = _send_lxmf_message(rns_to, text)
                stat_key = "rns_tx"
            else:
                ok = False
                stat_key = None
                err_msg = "unknown dest"

            ts = time.strftime("%H:%M:%S")
            ts_full = time.strftime("%Y-%m-%d %H:%M:%S")
            status_str = "Submitted" if ok else f"Failed ({err_msg})"
            if ref and ref in _receipts:
                with _state_lock:
                    _receipts[ref]["result"][dest] = status_str
            if ok:
                with _state_lock:
                    if stat_key:
                        _stats[stat_key] += 1
                    if route:
                        _stats["relayed"] += 1
                    _traffic.append((time.monotonic(), dest, "TX"))
                    _chat_log.append({
                        "ts": ts, "proto": dest, "dir": "TX",
                        "from": OUR_MT_HEX if dest == "MT" else (_our_lxmf_addr[:10] if dest == "RNS" else _node_name),
                        "from_id": OUR_MT_HEX if dest == "MT" else (_our_lxmf_addr if dest == "RNS" else _node_name),
                        "to": rns_to[:12] if dest == "RNS" else "broadcast",
                        "kind": "text", "body": text, "rssi": None, "snr": None,
                    })
                _db_insert(ts_full, f"{dest} TX", dest, _node_name, text)
                _log_relay(f"{dest} TX", f"{text} ({route or rns_to[:12] or 'manual'})")
            else:
                _log_relay("ERROR", f"{dest} TX failed ({err_msg})")
            time.sleep(0.8)
        except Exception as e:
            _log_relay("ERROR", f"TX error: {e}")


def _handle_tcp_client(conn):
    in_frame = False
    esc = False
    buf = bytearray()
    try:
        while True:
            data = conn.recv(1024)
            if not data:
                break
            for b in data:
                if b == FEND:
                    if in_frame and len(buf) >= 2 and buf[0] == CMD_DATA:
                        # Prepend 1-byte RNode air header (random_nibble << 4) so RNode peers accept the frame
                        rnode_pkt = bytes([(secrets.randbits(4) << 4)]) + bytes(buf[1:])
                        if _send_serial_frame(CMD_DATA, rnode_pkt):
                            with _state_lock:
                                _stats["rns_tx"] += 1
                                _traffic.append((time.monotonic(), "RNS", "TX"))
                    in_frame = True
                    esc = False
                    buf.clear()
                elif in_frame:
                    if esc:
                        if b == TFEND:
                            buf.append(FEND)
                        elif b == TFESC:
                            buf.append(FESC)
                        esc = False
                    elif b == FESC:
                        esc = True
                    else:
                        buf.append(b)
    except Exception:
        pass
    finally:
        with _tcp_lock:
            if conn in _tcp_clients:
                _tcp_clients.remove(conn)
        try:
            conn.close()
        except Exception:
            pass


def _tcp_kiss_server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", TCP_KISS_PORT))
    srv.listen(8)
    while True:
        conn, _ = srv.accept()
        with _tcp_lock:
            _tcp_clients.append(conn)
        threading.Thread(target=_handle_tcp_client, args=(conn,), daemon=True).start()


def _send_lxmf_message(dest_hex: str, text: str):
    if not _rns_ready or _lxmf_router is None or _lxmf_dest is None:
        return False, "RNS/LXMF not ready"
    try:
        import RNS
        import LXMF
        clean = "".join(c for c in (dest_hex or "").lower() if c in "0123456789abcdef")
        if len(clean) != 32:
            return False, "invalid 32-hex address"
        dest_hash = bytes.fromhex(clean)
        rec_id = RNS.Identity.recall(dest_hash)
        if rec_id is None:
            RNS.Transport.request_path(dest_hash)
            for _ in range(16):
                time.sleep(0.5)
                rec_id = RNS.Identity.recall(dest_hash)
                if rec_id is not None:
                    break
        if rec_id is None:
            return False, "no path / identity"
        rns_dest = RNS.Destination(rec_id, RNS.Destination.OUT, RNS.Destination.SINGLE, "lxmf", "delivery")
        method = LXMF.LXMessage.OPPORTUNISTIC if len(text.encode("utf-8")) <= 200 else LXMF.LXMessage.DIRECT
        msg = LXMF.LXMessage(rns_dest, _lxmf_dest, text, desired_method=method)
        _lxmf_router.handle_outbound(msg)
        return True, ""
    except Exception as e:
        return False, str(e)[:40]


def _rns_lxmf_worker():
    global _rns_ready, _our_lxmf_addr, _lxmf_router, _lxmf_dest
    # Brief pause so _tcp_kiss_server (:7634) and _serial_worker are listening
    time.sleep(1.5)
    try:
        import RNS
        import LXMF
        RNS.Reticulum()
        if LXMF_ID_PATH.exists():
            ident = RNS.Identity.from_file(str(LXMF_ID_PATH))
        else:
            ident = RNS.Identity()
            ident.to_file(str(LXMF_ID_PATH))
        LXMF_STORAGE.mkdir(parents=True, exist_ok=True)
        router = LXMF.LXMRouter(identity=ident, storagepath=str(LXMF_STORAGE))
        dest = router.register_delivery_identity(ident, display_name=_node_name)

        def on_lxmf_delivery(message):
            try:
                src_hex = message.source_hash.hex() if message.source_hash else "unknown"
                content = message.content_as_string() if hasattr(message, "content_as_string") else str(message.content)
                with _state_lock:
                    peer = _lxmf_peers.get(src_hex, {})
                    sender_name = peer.get("name") or src_hex[:12]
                    _chat_log.append({
                        "ts": time.strftime("%H:%M:%S"), "proto": "RNS", "dir": "RX",
                        "from": sender_name, "from_id": src_hex,
                        "to": _our_lxmf_addr[:12], "kind": "text",
                        "body": content, "rssi": None, "snr": None,
                    })
                    _traffic.append((time.monotonic(), "RNS", "RX"))
                _upsert_node("RNS", src_hex, name=sender_name)
                _db_insert(time.strftime("%Y-%m-%d %H:%M:%S"), "RNS RX", "RNS", sender_name, content)
                _log_relay("RNS RX", f"{sender_name}: {content}")
            except Exception as e:
                _log_relay("ERROR", f"LXMF RX error: {e}")

        class AnnounceHandler:
            aspect_filter = None

            def received_announce(self, destination_hash, announced_identity, app_data):
                try:
                    h_hex = destination_hash.hex()
                    name = ""
                    if app_data:
                        try:
                            raw_s = app_data.decode("utf-8", errors="ignore").strip()
                            # strip msgpack/non-printable prefix if present
                            name = "".join(ch for ch in raw_s if ch.isprintable()).strip()
                        except Exception:
                            pass
                    now = time.monotonic()
                    with _state_lock:
                        if h_hex != _our_lxmf_addr:
                            _lxmf_peers[h_hex] = {"hash": h_hex, "name": name or h_hex[:12], "mono": now}
                    _upsert_node("RNS", h_hex, name=name or h_hex[:12])
                except Exception:
                    pass

        router.register_delivery_callback(on_lxmf_delivery)
        RNS.Transport.register_announce_handler(AnnounceHandler())
        _lxmf_router = router
        _lxmf_dest = dest
        _our_lxmf_addr = dest.hash.hex()
        _rns_ready = True
        _log_relay("SYSTEM", f"RNS/LXMF ready: {_our_lxmf_addr}")
        dest.announce()
    except Exception as e:
        _log_relay("ERROR", f"RNS/LXMF init failed: {e}")


def _sys_metrics() -> dict:
    cpu = 0
    ram = 0
    temp = None
    try:
        load1 = float(Path("/proc/loadavg").read_text().split()[0])
        cores = os.cpu_count() or 1
        cpu = min(100, int(round(load1 / cores * 100)))
    except Exception:
        pass
    try:
        info = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2:
                info[parts[0].rstrip(":")] = int(parts[1])
        tot = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        if tot > 0:
            ram = min(100, int(round((tot - avail) / tot * 100)))
    except Exception:
        pass
    try:
        for p in ("/sys/class/thermal/thermal_zone0/temp", "/sys/class/thermal/thermal_zone1/temp"):
            if os.path.exists(p):
                v = int(Path(p).read_text().strip())
                temp = round(v / 1000.0 if v > 1000 else float(v))
                break
    except Exception:
        pass
    return {"cpu": cpu, "ram": ram, "temp": temp}


def _nomadnet_pages():
    pages_dir = Path("/root/.nomadnetwork/storage/pages")
    if not pages_dir.exists():
        return []
    out = []
    for p in sorted(pages_dir.glob("*.mu")):
        try:
            out.append({"name": p.name, "size": p.stat().st_size, "preview": p.read_text(errors="replace")[:500]})
        except Exception:
            pass
    return out


# ---- Flask Routes ----

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/state")
def api_state():
    now = time.monotonic()
    with _state_lock:
        sigs = {}
        for p, dq in _signals.items():
            sigs[p] = [
                {"age": round(max(0.0, now - it["t"]), 2),
                 **({k: v for k, v in it.items() if k != "t"})}
                for it in dq if now - it["t"] <= SIGNAL_WINDOW_SEC
            ]
        bins = {p: [0] * 12 for p in ("RNS", "MT", "MC")}
        for t, p, _d in _traffic:
            age = int((now - t) // 5)
            if 0 <= age < 12 and p in bins:
                bins[p][11 - age] += 1
        nodes_list = sorted(
            [dict(row, age=max(0, int(now - row["mono"]))) for row in _nodes.values()],
            key=lambda x: x["age"],
        )
        lxmf_list = sorted(
            [{"hash": p["hash"], "name": p["name"], "age": max(0, int(now - p["mono"]))} for p in _lxmf_peers.values()],
            key=lambda x: x["age"],
        )
        return jsonify({
            "serial_connected": _serial_connected,
            "serial_port": SERIAL_PORT,
            "serial_error": _serial_error,
            "tcp_kiss_clients": len(_tcp_clients),
            "our_mt_id": OUR_MT_HEX,
            "node_name": _node_name,
            "node_short": _node_short,
            "mt_psk_b64": _MT_PSK_B64,
            "mt_chan_hash": _MT_DEFAULT_CHAN_HASH,
            "mc_psk_hex": _MC_PSK_HEX,
            "mc_hashtags": _MC_HASHTAGS,
            "our_lxmf_addr": _our_lxmf_addr,
            "rns_ready": _rns_ready,
            "lxmf_peers": lxmf_list,
            "uptime": int(now - _started_mono),
            "sys": _sys_metrics(),
            "bridge_enabled": _bridge_enabled,
            "slot_mask": {
                "rns": bool(_slot_mask & 1),
                "mt": bool(_slot_mask & 2),
                "mc": bool(_slot_mask & 4),
            },
            "slots": SLOTS,
            "stats": dict(_stats),
            "chat": list(_chat_log),
            "air": list(reversed(_air_log))[:80],
            "relay": list(reversed(_relay_log))[:80],
            "signals": sigs,
            "traffic": bins,
            "nodes": nodes_list,
            "receipts": list(reversed(_receipts.values()))[:15],
            "nomadnet_pages": _nomadnet_pages(),
        })


@app.route("/api/send/review", methods=["POST"])
def api_send_review():
    d = request.get_json(silent=True) or {}
    dest = d.get("dest", "")
    text = d.get("text", "")
    rns_to = "".join(c for c in str(d.get("rns_to", "")).lower() if c in "0123456789abcdef")
    if dest not in ("MT", "MC", "both", "RNS"):
        return jsonify({"error": "Select destination (MT, MC, both, or RNS)"}), 400
    if dest == "RNS" and len(rns_to) != 32:
        return jsonify({"error": "Enter a valid 32-hex Reticulum/LXMF address"}), 400
    if not isinstance(text, str) or not text.strip() or "\0" in text or len(text.encode("utf-8")) > 120:
        return jsonify({"error": "Message must be 1–120 UTF-8 bytes"}), 400
    if not _serial_connected:
        return jsonify({"error": "Heltec V3 USB serial not connected"}), 400
    ports = ["MT", "MC"] if dest == "both" else [dest]
    ticket = secrets.token_urlsafe(20)
    ref = secrets.token_hex(4).upper()
    with _state_lock:
        now = time.monotonic()
        for k in list(_reviews):
            if _reviews[k][0] <= now:
                del _reviews[k]
        _reviews[ticket] = (now + 60, ref, ports, text.strip(), rns_to)
    return jsonify({"ticket": ticket, "ref": ref, "ports": ports, "text": text.strip(), "rns_to": rns_to})


@app.route("/api/send/confirm", methods=["POST"])
def api_send_confirm():
    d = request.get_json(silent=True) or {}
    ticket = d.get("ticket", "")
    with _state_lock:
        entry = _reviews.pop(ticket, None)
        if not entry:
            return jsonify({"error": "Review expired or already used"}), 400
        expires, ref, ports, text, rns_to = entry
        if time.monotonic() >= expires:
            return jsonify({"error": "Review expired"}), 400
        if not _serial_connected:
            return jsonify({"error": "Serial disconnected"}), 400
        receipt = {
            "ref": ref,
            "time": time.strftime("%H:%M:%S"),
            "text": text,
            "result": {p: "Queued" for p in ports},
        }
        _receipts[ref] = receipt
        if len(_receipts) > 30:
            oldest = next(iter(_receipts))
            if oldest != ref:
                _receipts.pop(oldest, None)
    for p in ports:
        _send_queue.put((p, text, None, ref, rns_to))
    return jsonify({"ok": True, "receipt": receipt})


@app.route("/api/rns/announce", methods=["POST"])
def api_rns_announce():
    if not _rns_ready or _lxmf_dest is None:
        return jsonify({"error": "RNS/LXMF not ready yet"}), 400
    try:
        _lxmf_dest.announce()
        _log_relay("RNS TX", f"LXMF Announce sent ({_our_lxmf_addr[:12]}...)")
        return jsonify({"ok": True, "addr": _our_lxmf_addr})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/node/name", methods=["POST"])
def api_node_name():
    global _node_name, _node_short
    d = request.get_json(silent=True) or {}
    name = str(d.get("name", "")).strip()[:24]
    short = str(d.get("short", "")).strip()[:4]
    if not name:
        return jsonify({"error": "Name cannot be empty"}), 400
    if not short:
        short = name[:4].upper()
    _node_name = name
    _node_short = short
    try:
        NODE_NAME_PATH.write_text(json.dumps({"name": name, "short": short}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    if _rns_ready and _lxmf_dest is not None:
        try:
            _lxmf_dest.display_name = name
            _lxmf_dest.announce()
        except Exception:
            pass
    mt_ok = _send_serial_frame(CMD_SLOT1_DATA, encode_meshtastic_nodeinfo(name, short))
    _log_relay("SYSTEM", f"Node name set to '{name}' [{short}] (MT NodeInfo {'sent' if mt_ok else 'skipped'})")
    return jsonify({"ok": True, "name": name, "short": short})


@app.route("/api/bridge/toggle", methods=["POST"])
def api_bridge_toggle():
    global _bridge_enabled
    d = request.get_json(silent=True) or {}
    _bridge_enabled = bool(d.get("enabled", not _bridge_enabled))
    _log_relay("SYSTEM", f"MT ↔ MC Bridge {'enabled' if _bridge_enabled else 'paused'}")
    return jsonify({"bridge_enabled": _bridge_enabled})


@app.route("/api/slots", methods=["POST"])
def api_slots():
    global _slot_mask
    d = request.get_json(silent=True) or {}
    mask = (1 if d.get("rns", True) else 0) | (2 if d.get("mt", True) else 0) | (4 if d.get("mc", True) else 0)
    if mask == 0:
        return jsonify({"error": "At least one RF slot must remain enabled"}), 400
    _slot_mask = mask
    ok = _send_serial_frame(CMD_SLOT_MASK, bytes([_slot_mask]))
    _log_relay("SYSTEM", f"RF slots mask -> {bin(_slot_mask)} ({'sent' if ok else 'queued'})")
    return jsonify({"ok": True, "slot_mask": {"rns": bool(mask & 1), "mt": bool(mask & 2), "mc": bool(mask & 4)}})


@app.route("/api/slots/rf", methods=["POST"])
def api_slots_rf():
    d = request.get_json(silent=True) or {}
    if d.get("reset"):
        for k, v in DEFAULT_SLOTS.items():
            SLOTS[k] = dict(v)
    else:
        for k_str, item in (d.get("slots") or {}).items():
            idx = int(k_str)
            if idx not in SLOTS or not isinstance(item, dict):
                continue
            try:
                fmhz = float(item.get("freq_mhz", SLOTS[idx]["freq_mhz"]))
                bw = float(item.get("bw_khz", SLOTS[idx]["bw_khz"]))
                sf = int(item.get("sf", SLOTS[idx]["sf"]))
                cr = int(item.get("cr", SLOTS[idx]["cr"]))
                sw_raw = item.get("sync", SLOTS[idx]["sync"])
                sw = int(sw_raw, 16) if isinstance(sw_raw, str) else int(sw_raw)
                pwr = int(item.get("power", SLOTS[idx]["power"]))
            except Exception as e:
                return jsonify({"error": f"Invalid slot {idx}: {e}"}), 400
            if not (400.0 <= fmhz <= 930.0) or not (7.8 <= bw <= 500.0) or not (6 <= sf <= 12) or not (5 <= cr <= 8):
                return jsonify({"error": f"Out of range for slot {idx} (400-930 MHz, SF6-12, CR5-8)"}), 400
            SLOTS[idx].update({
                "freq_mhz": round(fmhz, 3), "bw_khz": bw, "sf": sf, "cr": cr,
                "sync": sw & 0xFF, "power": max(2, min(22, pwr)),
                "freq": f"{fmhz:.3f}", "params": f"SF{sf} BW{bw:g}",
            })
    try:
        SLOTS_CFG_PATH.write_text(json.dumps({str(k): v for k, v in SLOTS.items()}, indent=2), encoding="utf-8")
    except Exception:
        pass
    _push_slots_to_modem()
    _log_relay("SYSTEM", "RF slot frequencies/params updated")
    return jsonify({"ok": True, "slots": SLOTS})


@app.route("/api/firmware/flash", methods=["POST"])
def api_firmware_flash():
    global _flashing, _serial_conn, _serial_connected
    f = request.files.get("file")
    if not f or not f.filename.endswith(".bin"):
        return jsonify({"error": "Upload a .bin firmware file"}), 400
    tmp_bin = Path("/tmp/trimodem_web_flash.bin")
    f.save(str(tmp_bin))
    port = _pick_serial_port()
    _flashing = True
    try:
        with _serial_tx_lock:
            if _serial_conn is not None:
                try:
                    _serial_conn.close()
                except Exception:
                    pass
                _serial_conn = None
        _serial_connected = False
        time.sleep(1.0)
        esptool_bin = str(Path(sys.executable).parent / "esptool")
        cmd = [esptool_bin, "--chip", "esp32s3", "--port", port, "--baud", "921600", "write_flash", "0x10000", str(tmp_bin)]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        out = (res.stdout or "") + "\n" + (res.stderr or "")
        _log_relay("SYSTEM", f"Firmware flash exit={res.returncode} on {port}")
        return jsonify({"ok": res.returncode == 0, "output": out[-2000:]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        _flashing = False


@app.route("/api/usb/reconnect", methods=["POST"])
def api_usb_reconnect():
    global _serial_conn, _serial_connected
    with _serial_tx_lock:
        if _serial_conn is not None:
            try:
                _serial_conn.close()
            except Exception:
                pass
            _serial_conn = None
    _serial_connected = False
    _log_relay("SYSTEM", "USB serial reconnect requested")
    return jsonify({"ok": True})


@app.route("/api/radio/config", methods=["POST"])
def api_radio_config():
    d = request.get_json(silent=True) or {}
    try:
        _apply_radio_cfg(
            d.get("mt_psk_b64", _MT_PSK_B64),
            d.get("mt_chan_hash", _MT_DEFAULT_CHAN_HASH),
            d.get("mc_psk_hex", _MC_PSK_HEX),
            d.get("mc_hashtags", _MC_HASHTAGS),
        )
        RADIO_CFG_PATH.write_text(
            json.dumps({
                "mt_psk_b64": _MT_PSK_B64,
                "mt_chan_hash": _MT_DEFAULT_CHAN_HASH,
                "mc_psk_hex": _MC_PSK_HEX,
                "mc_hashtags": _MC_HASHTAGS,
            }),
            encoding="utf-8",
        )
        _log_relay("SYSTEM", f"Radio channel keys updated (MT ch={_MT_DEFAULT_CHAN_HASH})")
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/diagnostic")
def api_diagnostic():
    with _state_lock:
        report = {
            "uptime_sec": int(time.monotonic() - _started_mono),
            "serial_connected": _serial_connected,
            "serial_port": SERIAL_PORT,
            "serial_error": _serial_error,
            "rns_ready": _rns_ready,
            "tcp_kiss_clients": len(_tcp_clients),
            "bridge_enabled": _bridge_enabled,
            "slot_mask": {"rns": bool(_slot_mask & 1), "mt": bool(_slot_mask & 2), "mc": bool(_slot_mask & 4)},
            "stats": dict(_stats),
            "nodes_count": len(_nodes),
        }
    return Response(
        json.dumps(report, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=trimodem-diagnostic.json"},
    )


@app.route("/api/history")
def api_history():
    with _state_lock:
        rows = _db.execute(
            "SELECT ts, kind, net, sender, text, rssi, snr FROM events ORDER BY id DESC LIMIT 500"
        ).fetchall()
    return jsonify([
        {"ts": r[0], "kind": r[1], "net": r[2], "sender": r[3], "text": r[4], "rssi": r[5], "snr": r[6]}
        for r in rows
    ])


@app.route("/api/history.csv")
def api_history_csv():
    with _state_lock:
        rows = _db.execute(
            "SELECT ts, kind, net, sender, text, rssi, snr FROM events ORDER BY id DESC LIMIT 500"
        ).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["time", "kind", "net", "sender", "text", "rssi", "snr"])
    for r in reversed(rows):
        w.writerow(r)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=trimodem-history.csv"},
    )


if __name__ == "__main__":
    threading.Thread(target=_serial_worker, daemon=True).start()
    threading.Thread(target=_tx_worker, daemon=True).start()
    threading.Thread(target=_tcp_kiss_server, daemon=True).start()
    threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=WEB_PORT, threaded=True, use_reloader=False),
        daemon=True,
    ).start()
    _rns_lxmf_worker()
    while True:
        time.sleep(1.0)
