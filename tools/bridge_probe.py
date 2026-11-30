"""Testtool voor de connector-ts bridge.

Voorbeelden:
  python bridge_probe.py --port 7601 events 20                # events 20 s tonen
  python bridge_probe.py --port 7601 cmd channels              # commando sturen
  python bridge_probe.py --port 7601 tone 440 2                # 2 s toon van 440 Hz afspelen
  python bridge_probe.py --port 7602 record 10 /tmp/out        # 10 s spraak per client opslaan als WAV

Token via env DJBOT_BRIDGE_TOKEN.
"""
import argparse
import math
import os
import socket
import struct
import sys
import threading
import time
import wave

F_AUTH, F_EVENT, F_VOICE, F_COMMAND, F_AUDIO_OUT, F_AUDIO_CLEAR = 0x00, 0x01, 0x02, 0x10, 0x11, 0x12
RATE = 48000


def send_frame(sock, ftype, payload: bytes):
    sock.sendall(struct.pack(">BI", ftype, len(payload)) + payload)


def recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("bridge closed")
        buf += chunk
    return buf


def recv_frame(sock):
    ftype, length = struct.unpack(">BI", recv_exact(sock, 5))
    return ftype, recv_exact(sock, length) if length else b""


def connect(host, port):
    token = os.environ.get("DJBOT_BRIDGE_TOKEN", "")
    s = socket.create_connection((host, port), timeout=5)
    s.settimeout(None)
    send_frame(s, F_AUTH, token.encode())
    return s


def reader(sock, until, on_voice=None, quiet_voice=True):
    voice_bytes = {}
    sock.settimeout(0.5)
    while time.time() < until:
        try:
            ftype, payload = recv_frame(sock)
        except socket.timeout:
            continue
        if ftype == F_EVENT:
            print("EVENT", payload.decode(errors="replace"), flush=True)
        elif ftype == F_VOICE:
            clid = payload[0] | (payload[1] << 8)
            voice_bytes[clid] = voice_bytes.get(clid, 0) + len(payload) - 2
            if on_voice:
                on_voice(clid, payload[2:])
    return voice_bytes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7601)
    ap.add_argument("action")
    ap.add_argument("args", nargs="*")
    a = ap.parse_args()
    sock = connect(a.host, a.port)

    if a.action == "events":
        reader(sock, time.time() + float(a.args[0] if a.args else 10))
    elif a.action == "cmd":
        send_frame(sock, F_COMMAND, "\t".join(a.args).encode())
        reader(sock, time.time() + 2)
    elif a.action == "tone":
        freq, secs = float(a.args[0]), float(a.args[1])
        n = int(RATE * secs)
        pcm = b"".join(struct.pack("<h", int(6000 * math.sin(2 * math.pi * freq * i / RATE))) for i in range(n))
        send_frame(sock, F_AUDIO_OUT, pcm)
        reader(sock, time.time() + secs + 1.5)
    elif a.action == "play":
        with wave.open(a.args[0]) as w:
            assert w.getframerate() == RATE and w.getnchannels() == 1 and w.getsampwidth() == 2, "need 48 kHz mono s16 wav"
            pcm = w.readframes(w.getnframes())
        send_frame(sock, F_AUDIO_OUT, pcm)
        reader(sock, time.time() + len(pcm) / 2 / RATE + 1.5)
    elif a.action == "record":
        secs, outdir = float(a.args[0]), a.args[1]
        os.makedirs(outdir, exist_ok=True)
        chunks = {}
        lock = threading.Lock()

        def on_voice(clid, pcm):
            with lock:
                chunks.setdefault(clid, []).append(pcm)

        reader(sock, time.time() + secs, on_voice)
        for clid, parts in chunks.items():
            path = os.path.join(outdir, f"client_{clid}.wav")
            with wave.open(path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(RATE)
                w.writeframes(b"".join(parts))
            print("WROTE", path, sum(len(p) for p in parts) // 2 / RATE, "s")
    else:
        sys.exit(f"unknown action {a.action}")


if __name__ == "__main__":
    main()
