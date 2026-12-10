"""Shared config + readiness gate for the black-box suite.

Everything comes from QE_* env vars (not LT_*, which is LibreTranslate's own
config namespace). No LibreTranslate imports: the suite only speaks HTTP.
"""
import os
import time
from dataclasses import dataclass

import pytest
import requests


def _require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.exit(f"Missing required env var {name}. See qe/README.md.", returncode=2)
    return value


@dataclass(frozen=True)
class Config:
    base_url: str
    api_key: str            # high-quota key for control/payload tests
    rl_key: str             # dedicated low-quota key, used ONLY by the rate-limit tests
    rl_limit: int           # requests/minute configured for rl_key
    char_limit: int         # server-wide LT_CHAR_LIMIT
    source: str
    target: str
    ready_timeout_s: int
    http_timeout_s: int


@pytest.fixture(scope="session")
def cfg() -> Config:
    return Config(
        base_url=_require("QE_BASE_URL").rstrip("/"),
        api_key=_require("QE_API_KEY"),
        rl_key=_require("QE_RATE_LIMITED_KEY"),
        rl_limit=int(_require("QE_RATE_LIMIT")),
        char_limit=int(_require("QE_CHAR_LIMIT")),
        source=os.environ.get("QE_SOURCE_LANG", "en"),
        target=os.environ.get("QE_TARGET_LANG", "es"),
        ready_timeout_s=int(os.environ.get("QE_READY_TIMEOUT_S", "900")),
        http_timeout_s=int(os.environ.get("QE_HTTP_TIMEOUT_S", "120")),
    )


@pytest.fixture(scope="session")
def http(cfg):
    s = requests.Session()
    s.headers["Content-Type"] = "application/json"
    yield s
    s.close()


@pytest.fixture(scope="session", autouse=True)
def service_ready(cfg, http):
    """Block until the service can actually translate, not just answer /health.

    /health returns {"status":"ok"} unconditionally (app.py `health()`), and
    model weights load lazily on the first translation, so a real /translate
    round-trip is the only trustworthy readiness signal from outside.
    """
    deadline = time.monotonic() + cfg.ready_timeout_s
    start = time.monotonic()
    last = "no response yet"
    while time.monotonic() < deadline:
        try:
            r = http.post(
                f"{cfg.base_url}/translate",
                json={"q": "ready?", "source": cfg.source, "target": cfg.target, "api_key": cfg.api_key},
                timeout=cfg.http_timeout_s,
            )
            if r.status_code == 200:
                print(f"\n[readiness] service translated OK after {time.monotonic() - start:.1f}s")
                return
            last = f"HTTP {r.status_code}: {r.text[:200]}"
            if r.status_code in (400, 403, 429):
                # Service is up but rejects our readiness call: config problem, not warm-up.
                break
        except requests.RequestException as e:
            last = f"{type(e).__name__}: {e}"
        time.sleep(5)
    pytest.exit(
        f"Service at {cfg.base_url} not ready to translate within {cfg.ready_timeout_s}s. Last: {last}",
        returncode=3,
    )
