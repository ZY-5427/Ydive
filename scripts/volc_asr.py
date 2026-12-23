"""Minimal Volcengine Doubao streaming ASR client (realtime v3 JSON protocol).

Stdlib only: a small RFC6455 WebSocket client over TLS + the JSON events from
https://docs.volcengine.com/docs/doubao-voice/real-time-speech-recognition

Flow (manual segmentation, one utterance per connection):
  connect (wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime, X-Api-Key)
  -> session.create (seed-asr-realtime-2.0, turn_detection: null)
  -> input_audio_buffer.append (base64 PCM, 100 ms chunks)
  -> input_audio_buffer.commit -> session.close
  -> wait conversation.item.input_audio_transcription.completed + session.closed
"""

from __future__ import annotations

import base64
import io
import json
import os
import queue
import select
import socket
import ssl
import struct
import threading
import time
import uuid
import wave
from urllib.parse import urlsplit

HOST = "openspeech.bytedance.com"
PATH = "/api/v3/speech-to-text/realtime"
WS_TIMEOUT = 20.0


def _endpoint(url: str | None) -> tuple[str, str, int]:
    if not url:
        return HOST, PATH, 443
    try:
        u = urlsplit(url)
    except ValueError:
        return HOST, PATH, 443
    if u.scheme not in ("ws", "wss") or not u.hostname:
        return HOST, PATH, 443
    path = u.path or PATH
    if u.query:
        path += "?" + u.query
    return u.hostname, path, int(u.port or (80 if u.scheme == "ws" else 443))


class WS:
    """Tiny text-frame WebSocket client (client-to-server frames are masked)."""

    def __init__(self, host: str, path: str, headers: dict, timeout: float = WS_TIMEOUT,
                 port: int = 443, secure: bool = True):
        raw = socket.create_connection((host, port), timeout=timeout)
        if secure:
            ctx = ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw, server_hostname=host)
        else:
            self.sock = raw
        self.sock.settimeout(timeout)
        self.buf = bytearray()
        self._frag = bytearray()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_hdr = host if port == 443 else f"{host}:{port}"
        req = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_hdr}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ] + [f"{k}: {v}" for k, v in headers.items()] + ["", ""]
        self.sock.sendall("\r\n".join(req).encode("ascii"))
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("websocket handshake: connection closed")
            head += chunk
        head, rest = head.split(b"\r\n\r\n", 1)
        self.buf.extend(rest)
        status = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 101 " not in status + " ":
            detail = ""
            try:
                self.sock.settimeout(1.0)
                for _ in range(3):
                    chunk = self.sock.recv(4096)
                    if not chunk:
                        break
                    detail += chunk.decode("utf-8", "replace")
            except Exception:
                pass
            raise RuntimeError(f"websocket handshake failed: {status} {detail[:300]}")

    def send_frame(self, opcode: int, payload: bytes = b"") -> None:
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        self.sock.sendall(bytes(header) + bytes(b ^ mask[i & 3] for i, b in enumerate(payload)))

    def send_text(self, text: str) -> None:
        self.send_frame(0x1, text.encode("utf-8"))

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise ConnectionError("websocket closed")
            self.buf.extend(chunk)
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def recv_text(self) -> str:
        fragments = bytearray()
        while True:
            b0, b1 = self._read(2)
            fin = b0 & 0x80
            opcode = b0 & 0x0F
            masked = b1 & 0x80
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if masked else None
            payload = self._read(n) if n else b""
            if mask:
                payload = bytes(p ^ mask[i & 3] for i, p in enumerate(payload))
            if opcode == 0x9:  # ping -> pong
                self.send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise ConnectionError("websocket closed by server")
            if opcode in (0x1, 0x2):
                fragments = bytearray(payload)
            elif opcode == 0x0:
                fragments.extend(payload)
            else:
                continue
            if fin:
                return fragments.decode("utf-8", "replace")

    def try_recv_text(self, timeout: float = 0.02) -> "str | None":
        """Return one text message, or None when none arrived within `timeout`.
        The bound covers the whole call (including partial frames and ping
        handling) and buffered bytes survive for the next call, so a server
        ping can never stall the caller's audio upload."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            while len(self.buf) >= 2:
                b0, b1 = self.buf[0], self.buf[1]
                fin = b0 & 0x80
                opcode = b0 & 0x0F
                masked = b1 & 0x80
                n = b1 & 0x7F
                pos = 2
                if n == 126:
                    if len(self.buf) < 4:
                        break
                    n = struct.unpack(">H", self.buf[2:4])[0]
                    pos = 4
                elif n == 127:
                    if len(self.buf) < 10:
                        break
                    n = struct.unpack(">Q", self.buf[2:10])[0]
                    pos = 10
                if masked:
                    pos += 4
                total = pos + n
                if len(self.buf) < total:
                    break
                payload = bytes(self.buf[pos:total])
                del self.buf[:total]
                if opcode == 0x9:  # ping -> pong, keep waiting (bounded)
                    self.send_frame(0xA, payload)
                    continue
                if opcode == 0xA:
                    continue
                if opcode == 0x8:
                    raise ConnectionError("websocket closed by server")
                if opcode in (0x1, 0x2):
                    self._frag = bytearray(payload)
                elif opcode == 0x0:
                    self._frag.extend(payload)
                else:
                    continue
                if fin and self._frag:
                    text = self._frag.decode("utf-8", "replace")
                    self._frag = bytearray()
                    return text
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            pending = 0
            try:
                pending = self.sock.pending() if hasattr(self.sock, "pending") else 0
            except Exception:
                pending = 0
            if not pending:
                try:
                    r, _, _ = select.select([self.sock], [], [], remaining)
                except (OSError, ValueError):
                    return None
                if not r:
                    return None
            try:
                chunk = self.sock.recv(65536)
            except (socket.timeout, TimeoutError, ssl.SSLWantReadError, BlockingIOError):
                return None
            if not chunk:
                raise ConnectionError("websocket closed")
            self.buf.extend(chunk)

    def _fill(self) -> None:
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("websocket closed")
        self.buf.extend(chunk)

    def close(self) -> None:
        try:
            self.send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def _error_text(ev: dict) -> str:
    return json.dumps(ev.get("error") or ev, ensure_ascii=False)[:300]


def _transcription_cfg(delay: str, keywords=None, model: str | None = None) -> dict:
    cfg = {"model": (model or "seed-asr-realtime-2.0").strip() or "seed-asr-realtime-2.0", "delay": delay}
    words: list[str] = []
    for w in keywords or []:
        w = " ".join(str(w).split())
        if w and w not in words:
            words.append(w)
    if words:
        cfg["keywords"] = words[:500]  # high 档直传热词容量 5000，个人词表远小于此
    return cfg


def transcribe(wav_bytes: bytes, api_key: str, timeout: float = WS_TIMEOUT, delay: str = "high",
               keywords=None, model: str | None = None, url: str | None = None) -> str:
    """Transcribe one 16-bit mono 16 kHz WAV clip through Doubao streaming ASR 2.0."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        rate, channels, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        pcm = w.readframes(w.getnframes())
    if width != 2 or channels != 1:
        raise ValueError(f"volc_asr expects 16-bit mono WAV, got {width * 8}-bit {channels}ch")
    if not pcm:
        return ""
    host, path, port = _endpoint(url)
    plain = bool(url and url.strip().lower().startswith("ws://"))
    ws = WS(host, path, {"X-Api-Key": api_key}, timeout=timeout, port=port, secure=not plain)
    try:
        ws.send_text(json.dumps({
            "type": "session.create", "event_id": str(uuid.uuid4()),
            "session": {"type": "transcription", "audio": {"input": {
                "format": {"type": "pcm", "rate": rate},
                "transcription": _transcription_cfg(delay, keywords, model),
                "turn_detection": None,
            }}},
        }, ensure_ascii=False))
        while True:
            ev = json.loads(ws.recv_text())
            t = ev.get("type")
            if t == "session.created":
                break
            if t in ("error", "session.failed"):
                raise RuntimeError(f"volc asr {t}: {_error_text(ev)}")
        chunk = 3200  # 100 ms at 16 kHz mono s16
        for i in range(0, len(pcm), chunk):
            ws.send_text(json.dumps({
                "type": "input_audio_buffer.append", "event_id": str(uuid.uuid4()),
                "audio": base64.b64encode(pcm[i:i + chunk]).decode("ascii"),
            }))
        ws.send_text(json.dumps({"type": "input_audio_buffer.commit", "event_id": str(uuid.uuid4())}))
        ws.send_text(json.dumps({"type": "session.close", "event_id": str(uuid.uuid4())}))
        parts: list[str] = []
        while True:
            ev = json.loads(ws.recv_text())
            t = str(ev.get("type", ""))
            if t == "conversation.item.input_audio_transcription.completed":
                tr = (ev.get("transcript") or "").strip()
                if tr:
                    parts.append(tr)
            elif t == "session.closed":
                break
            elif t in ("error", "session.failed"):
                raise RuntimeError(f"volc asr {t}: {_error_text(ev)}")
            elif t == "conversation.item.input_audio_transcription.partial":
                continue
        return "".join(parts).strip()
    finally:
        ws.close()


class VolcStream:
    """Streaming one-utterance session with server VAD (partials + finals live).

    Emits tuples on the `events` queue:
      ("asr_partial", sid, text)   real-time partial transcript
      ("asr_final", sid, text)     sentence finished (server VAD or close flush)
      ("asr_error", sid, message)
      ("asr_closed", sid, None)
    """

    def __init__(self, api_key: str, events, sid: int, silence_ms: int = 800,
                 delay: str = "high", rate: int = 16000, keywords=None,
                 model: str | None = None, url: str | None = None):
        self.events = events
        self.sid = sid
        self.keywords = keywords
        self.model = model
        self.url = url
        self.send_q: "queue.Queue[tuple]" = queue.Queue()
        self._stop = threading.Event()
        self._pcm = bytearray()
        self._rate = rate
        self.thread = threading.Thread(target=self._run, args=(api_key, silence_ms, delay), daemon=True)
        self.thread.start()

    def send_pcm(self, data: bytes) -> None:
        if data:
            self.send_q.put(("pcm", data))

    def finish(self) -> None:
        self.send_q.put(("finish", None))

    def abort(self) -> None:
        self._stop.set()
        self.send_q.put(("abort", None))

    def _emit(self, kind: str, payload=None) -> None:
        self.events.put((kind, self.sid, payload))

    def _send_chunk(self, ws: "WS", chunk: bytes) -> None:
        ws.send_text(json.dumps({
            "type": "input_audio_buffer.append", "event_id": str(uuid.uuid4()),
            "audio": base64.b64encode(chunk).decode("ascii"),
        }))

    def _run(self, api_key: str, silence_ms: int, delay: str) -> None:
        ws = None
        try:
            host, path, port = _endpoint(self.url)
            plain = bool(self.url and self.url.strip().lower().startswith("ws://"))
            ws = WS(host, path, {"X-Api-Key": api_key}, timeout=15.0, port=port, secure=not plain)
            ws.send_text(json.dumps({
                "type": "session.create", "event_id": str(uuid.uuid4()),
                "session": {"type": "transcription", "audio": {"input": {
                    "format": {"type": "pcm", "rate": self._rate},
                    "transcription": _transcription_cfg(delay, self.keywords, self.model),
                    "turn_detection": {"type": "server_vad", "silence_duration_ms": silence_ms},
                }}},
            }, ensure_ascii=False))
            deadline = time.monotonic() + 10.0
            while True:
                raw = ws.try_recv_text(0.05)
                if raw is None:
                    if time.monotonic() > deadline:
                        raise TimeoutError("session.created timeout")
                    continue
                ev = json.loads(raw)
                t = str(ev.get("type", ""))
                if t == "session.created":
                    break
                if t in ("error", "session.failed"):
                    raise RuntimeError(f"{t}: {_error_text(ev)}")
        except Exception as exc:
            self._emit("asr_error", f"stream connect failed: {type(exc).__name__}: {exc}")
            if ws is not None:
                ws.close()
            self._emit("asr_closed", None)
            return

        finishing = False
        try:
            while not self._stop.is_set():
                try:
                    while True:
                        kind, data = self.send_q.get_nowait()
                        if kind == "pcm":
                            self._pcm.extend(data)
                        elif kind in ("finish", "abort"):
                            if not finishing:
                                while self._pcm:
                                    chunk = bytes(self._pcm[:3200])
                                    del self._pcm[:3200]
                                    self._send_chunk(ws, chunk)
                                ws.send_text(json.dumps({"type": "session.close", "event_id": str(uuid.uuid4())}))
                                finishing = True
                except queue.Empty:
                    pass
                while len(self._pcm) >= 3200:
                    chunk = bytes(self._pcm[:3200])
                    del self._pcm[:3200]
                    self._send_chunk(ws, chunk)
                raw = ws.try_recv_text(0.01)
                if raw is None:
                    continue
                ev = json.loads(raw)
                t = str(ev.get("type", ""))
                if t == "conversation.item.input_audio_transcription.partial":
                    pt = ev.get("partial_transcript") or ""
                    if pt:
                        self._emit("asr_partial", pt)
                elif t == "conversation.item.input_audio_transcription.completed":
                    self._emit("asr_final", (ev.get("transcript") or "").strip())
                elif t == "session.closed":
                    break
                elif t in ("error", "session.failed"):
                    self._emit("asr_error", f"{t}: {_error_text(ev)}")
                    if t == "session.failed":
                        break
        except Exception as exc:
            self._emit("asr_error", f"stream: {type(exc).__name__}: {exc}")
        finally:
            if ws is not None:
                ws.close()
            self._emit("asr_closed", None)
