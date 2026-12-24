"""Live capability probe for LLM reasoning/thinking effort levels.

Adapts the settings UI to ANY third-party OpenAI-compatible (or DeepSeek / Ark) API:
- probes which levels the specific model+endpoint actually accepts (HTTP 200),
- returns ONLY the supported levels (e.g. ["low", "high"] if off/medium are rejected),
- returns [] when the model rejects every reasoning/thinking parameter (UI then hides
  the thinking selector and sends no thinking fields at all),
- caches results per (protocol, base_url, model) in ~/.freefall/effort_caps.json.
  NEVER stores API keys on disk.

Probing sends tiny max_tokens=8 "hi" requests directly to the user's OWN configured
model endpoint (nothing else), max 4 workers concurrently (~2–4s total).
"""

from __future__ import annotations

import concurrent.futures
import json
import pathlib
import time
import urllib.error
import urllib.request

CACHE_FILE = pathlib.Path.home() / ".freefall" / "effort_caps.json"

# Candidate levels and their labels (order matters for consistent UI button order)
ALL_LEVELS = [
    ("off", "关"),
    ("low", "低"),
    ("medium", "中"),
    ("high", "高"),
    ("xhigh", "超高"),
    ("max", "极致"),
]

# Reasonable per-provider candidate subset to try probing (so we don't send invalid 'xhigh' to OpenAI unnecessarily,
# though even if sent and rejected it's correctly filtered out — keeping full 6 for OpenAI-compatible is fine and thorough).
CANDIDATES_BY_FAMILY = {
    "deepseek": ["off", "low", "medium", "high", "xhigh", "max"],
    "doubao-ark": ["off", "low", "medium", "high"],
    "default": ["off", "low", "medium", "high", "xhigh", "max"],
}


def _family(protocol: str) -> str:
    p = (protocol or "").strip().lower()
    if p == "deepseek":
        return "deepseek"
    if p == "doubao-ark":
        return "doubao-ark"
    return "default"


def payload_extra_for(family: str, code: str, model: str = "") -> dict:
    """Exact thinking fields sent for `code` (mirrors provider payload logic)."""
    ml = (model or "").lower()
    if family == "deepseek":
        if code == "off":
            return {"thinking": {"type": "disabled"}}
        return {"thinking": {"type": "enabled"}, "reasoning_effort": code}
    if family == "doubao-ark" or "doubao" in ml or "seed" in ml:
        if code == "off":
            return {"thinking": {"type": "disabled"}}
        eff = code if code in ("low", "medium", "high") else "high"
        return {"thinking": {"type": "enabled"}, "reasoning_effort": eff}
    # Generic OpenAI-compatible (incl. Ollama & OpenAI)
    if code == "off":
        out = {"reasoning_effort": "none"}
        return out
    return {"reasoning_effort": code}


def build_probe_url(protocol: str, base_url: str) -> str:
    b = (base_url or "").strip().rstrip("/")
    if not b:
        if protocol == "deepseek":
            b = "https://api.deepseek.com"
        elif protocol == "doubao-ark":
            b = "https://ark.cn-beijing.volces.com/api/v3"
        elif protocol == "openai":
            b = "https://api.openai.com/v1"
        else:
            b = "http://localhost:8000/v1"
    if b.endswith("/chat/completions"):
        return b
    return b + "/chat/completions"


def _test_one(url: str, headers: dict, model: str, family: str, code: str, timeout: float = 9.0):
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 8,
        "stream": False,
    }
    body.update(payload_extra_for(family, code, model))
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
            if 200 <= resp.status < 300:
                return code, True, "ok"
            return code, False, f"http {resp.status}"
    except urllib.error.HTTPError as e:
        err_txt = ""
        try:
            err_txt = e.read().decode("utf-8", errors="ignore")[:300]
        except Exception:
            pass
        if e.code in (401, 403):
            return code, False, f"auth {e.code}"
        return code, False, f"http {e.code}: {err_txt[:80]}"
    except Exception as e:
        return code, False, f"err {type(e).__name__}"


def probe_efforts_sync(protocol: str, base_url: str, api_key: str, model: str, timeout: float = 9.0):
    """Probe and return (supported_codes_list, status_str).
    status_str: 'ok' (probed successfully), 'auth_error' (key rejected), 'network_error' (all timed out)."""
    url = build_probe_url(protocol, base_url)
    key = (api_key or "").strip()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    family = _family(protocol)
    cands = CANDIDATES_BY_FAMILY.get(family, CANDIDATES_BY_FAMILY["default"])

    results = {}
    statuses = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        futs = [ex.submit(_test_one, url, headers, model, family, c, timeout) for c in cands]
        for f in futs:
            try:
                code, ok, st = f.result()
                results[code] = ok
                statuses.append(st)
            except Exception:
                pass

    if statuses and all(s.startswith("auth ") for s in statuses):
        return None, "auth_error"
    # If every request failed with network error (no http response at all), don't trust an empty list
    if statuses and all(s.startswith("err ") for s in statuses):
        return None, "network_error"

    ordered = [c for c in cands if results.get(c, False)]
    return ordered, "ok"


def _cache_key(protocol: str, base_url: str, model: str) -> str:
    return f"{protocol}|{base_url.strip().rstrip('/')}|{model.strip()}"


def load_cached(protocol: str, base_url: str, model: str):
    """Return cached supported_codes list or None if not cached yet."""
    try:
        d = json.loads(CACHE_FILE.read_text(encoding="utf-8-sig"))
        ent = d.get(_cache_key(protocol, base_url, model))
        if isinstance(ent, dict) and isinstance(ent.get("codes"), list):
            return list(ent["codes"])
    except Exception:
        pass
    return None


def save_cached(protocol: str, base_url: str, model: str, codes: list[str]) -> None:
    try:
        d = {}
        if CACHE_FILE.exists():
            try:
                d = json.loads(CACHE_FILE.read_text(encoding="utf-8-sig"))
                if not isinstance(d, dict):
                    d = {}
            except Exception:
                d = {}
        # Never store api_key; only protocol/url/model -> supported codes
        d[_cache_key(protocol, base_url, model)] = {"codes": list(codes), "ts": int(time.time())}
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
