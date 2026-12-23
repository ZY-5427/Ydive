"""FreeFall local speaker verification (CAM++ ONNX) — non-blocking v2.

Design rules (learned from the v1 hang):
- NEVER blocks the daemon/UI thread. Every check runs on a fresh daemon thread
  with a hard wall-clock timeout; on timeout or ANY error the caller gets
  ok=True (fail-open: let the user's command through, never wedge the HUD).
- Every thread-local stream is created and discarded within one call; no shared
  stream objects across threads.
- Standard threshold is deliberately lenient (0.38 cosine): short everyday
  commands from the owner pass easily while strangers' chatter is filtered.
- Audio never leaves the machine; profile stores embedding vectors only.
"""

from __future__ import annotations

import json
import pathlib
import queue
import threading
import time

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent
MODEL_PATH = ROOT / "models" / "campplus_zh_cn.onnx"
STATE_DIR = pathlib.Path.home() / ".freefall"
PROFILE_PATH = STATE_DIR / "speaker_profile.json"
CONFIG_PATH = STATE_DIR / "speaker_lock.json"

SAMPLE_RATE = 16000

# Lenient defaults: real voice varies with distance/room noise.
LEVELS = {
    "loose": 0.32,
    "standard": 0.38,
    "strict": 0.46,
}
LEVEL_LABELS = {"loose": "宽松", "standard": "标准", "strict": "严格"}
DEFAULT_LEVEL = "loose"
DEFAULT_TIMEOUT_S = 0.85

_init_lock = threading.Lock()
_extractor = None


def load_config() -> dict:
    try:
        d = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    level = str(d.get("level", DEFAULT_LEVEL))
    if level not in LEVELS:
        level = DEFAULT_LEVEL
    return {
        "enabled": bool(d.get("enabled", False)),
        "level": level,
        "threshold": float(d.get("threshold") or LEVELS[level]),
    }


def save_config(cfg: dict) -> dict:
    cur = load_config()
    cur.update(cfg or {})
    level = cur.get("level") if cur.get("level") in LEVELS else DEFAULT_LEVEL
    cur["level"] = level
    if "threshold" not in (cfg or {}):
        cur["threshold"] = LEVELS[level]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)
    return cur


def load_profile() -> dict | None:
    try:
        d = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
        embs = d.get("embeddings")
        if not isinstance(embs, list) or not embs:
            return None
        return d
    except Exception:
        return None


def is_enrolled() -> bool:
    return load_profile() is not None


def is_active() -> bool:
    return bool(load_config()["enabled"] and is_enrolled())


MODEL_DOWNLOAD_URLS = [
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
]


def _ensure_model() -> pathlib.Path:
    """Return model path; if missing (e.g. git source install), download once."""
    if MODEL_PATH.exists() and MODEL_PATH.stat().st_size > 1_000_000:
        return MODEL_PATH
    import urllib.request

    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for url in MODEL_DOWNLOAD_URLS:
        tmp = MODEL_PATH.with_suffix(".onnx.download")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "FreefallVoice/19"})
            with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as fh:
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    fh.write(chunk)
            if tmp.stat().st_size < 10_000_000:
                raise RuntimeError("downloaded model too small")
            tmp.replace(MODEL_PATH)
            return MODEL_PATH
        except Exception as exc:
            last_err = exc
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
    raise RuntimeError(f"speaker model missing and download failed: {last_err}")


def _get_extractor():
    global _extractor
    with _init_lock:
        if _extractor is None:
            import sherpa_onnx

            mpath = _ensure_model()
            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(mpath), num_threads=2, provider="cpu"
            )
            _extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
    return _extractor


def _to_float(pcm: bytes) -> np.ndarray:
    if not pcm:
        return np.zeros(0, dtype=np.float32)
    n = len(pcm) - (len(pcm) % 2)
    return np.frombuffer(pcm[:n], dtype=np.int16).astype(np.float32) / 32768.0


def voiced_waveform(pcm: bytes, min_speech_s: float = 0.4) -> tuple[np.ndarray | None, float]:
    x = _to_float(pcm)
    if x.size < SAMPLE_RATE * 0.25:
        return None, 0.0
    win = int(SAMPLE_RATE * 0.025)
    nwin = x.size // win
    if nwin == 0:
        return None, 0.0
    frames = x[: nwin * win].reshape(nwin, win)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    peak = float(np.percentile(rms, 90)) if nwin >= 4 else float(rms.max())
    if peak < 0.005:
        return None, 0.0
    thresh = max(0.005, 0.14 * peak)
    keep = rms >= thresh
    idx = np.flatnonzero(keep)
    if idx.size == 0:
        return None, 0.0
    max_gap = int(0.35 / 0.025)
    for a, b in zip(idx[:-1], idx[1:]):
        if 1 < b - a <= max_gap:
            keep[a:b] = True
    pad = 5
    padded = keep.copy()
    for i in idx:
        padded[max(0, i - pad):min(nwin, i + pad + 1)] = True
    out = np.concatenate([f for k, f in zip(padded, frames) if k])
    speech_s = out.size / SAMPLE_RATE
    if speech_s < min_speech_s:
        return None, speech_s
    max_len = SAMPLE_RATE * 6
    if out.size > max_len:
        out = out[(out.size - max_len) // 2:][:max_len]
    return out.astype(np.float32), speech_s


def _embed_waveform(ex, x: np.ndarray) -> np.ndarray | None:
    st = ex.create_stream()
    try:
        st.accept_waveform(SAMPLE_RATE, x)
        st.input_finished()
        emb = np.asarray(ex.compute(st), dtype=np.float64)
    finally:
        del st
    norm = float(np.linalg.norm(emb))
    if norm <= 1e-9 or not np.isfinite(norm):
        return None
    return emb / norm


def extract_segment_embeddings(pcm: bytes) -> list[list[float]]:
    y, _ = voiced_waveform(pcm, min_speech_s=0.25)
    if y is None:
        return []
    ex = _get_extractor()
    out: list[list[float]] = []
    chunk = int(SAMPLE_RATE * 3.0)
    step = int(SAMPLE_RATE * 1.5)
    starts = list(range(0, max(1, y.size - chunk + 1), step)) if y.size > chunk else [0]
    for s in starts:
        seg = y[s:s + chunk]
        if seg.size < SAMPLE_RATE * 0.5:
            continue
        try:
            emb = _embed_waveform(ex, seg)
        except Exception:
            emb = None
        if emb is not None:
            out.append([round(float(v), 6) for v in emb])
    if len(out) == 1 and y.size >= SAMPLE_RATE:
        emb2 = _embed_waveform(ex, y[:int(SAMPLE_RATE * 2)])
        if emb2 is not None:
            out.append([round(float(v), 6) for v in emb2])
    return out[:24]


def score_pcm(pcm: bytes) -> tuple[float, float]:
    prof = load_profile()
    if not prof:
        return -1.0, 0.0
    y, speech_s = voiced_waveform(pcm, min_speech_s=0.35)
    if y is None:
        # Not enough voiced audio to tell -> treat as inconclusive (caller fails open).
        return -1.0, speech_s
    ex = _get_extractor()
    emb = _embed_waveform(ex, y)
    if emb is None:
        return -1.0, speech_s
    ref = np.asarray(prof.get("embeddings") or [], dtype=np.float64)
    sims = ref @ emb
    k = max(1, min(4, sims.size // 3 + 1))
    return float(np.mean(np.sort(sims)[-k:])), speech_s


def verify_cb(pcm: bytes, callback, timeout: float = DEFAULT_TIMEOUT_S, threshold: float | None = None) -> None:
    """Non-blocking verify. Guarantees `callback(ok, score)` fires ONCE within
    `timeout` seconds on the caller's thread pool (via a timer thread).
    Fail-open: timeout / exception / inconclusive audio -> ok=True (let it pass).
    """
    done = threading.Event()

    def _finish(ok: bool, score: float) -> None:
        if done.is_set():
            return
        done.set()
        try:
            callback(bool(ok), float(score))
        except Exception:
            pass

    def _work():
        try:
            cfg = load_config()
            th = float(threshold if threshold is not None else cfg["threshold"])
            s, speech_s = score_pcm(pcm)
            if s < 0:
                # Inconclusive (too short / quiet) -> fail open so user is never blocked.
                _finish(True, s)
                return
            _finish(s >= th, s)
        except Exception:
            _finish(True, -1.0)

    def _watch():
        if not done.wait(timeout):
            _finish(True, -2.0)  # timeout -> fail open

    threading.Thread(target=_work, daemon=True).start()
    threading.Thread(target=_watch, daemon=True).start()


def warm_up() -> None:
    try:
        _get_extractor()
    except Exception:
        pass
