"""Black-box contract tests: API-key enforcement, per-key rate limits, payload limits.

Each test docstring states its SOURCE of expected behaviour:
  [code]  libretranslate/app.py at commit 343d953 (VERSION 1.10.0)
  [docs]  docs.libretranslate.com (installation / manage_api_keys / api_usage)
  [req]   a stated enterprise-gateway requirement (not promised by upstream)
Tests marked xfail(strict=True) are FINDINGS: they assert the correct behaviour,
fail today, and will turn red (XPASS->FAIL) if upstream fixes the behaviour, so
the suite gets updated instead of silently drifting.
"""
import pytest
from jsonschema import validate

# ---------------------------------------------------------------- schemas
TRANSLATE_OK = {
    "type": "object",
    "required": ["translatedText"],
    "properties": {
        "translatedText": {"type": "string", "minLength": 1},
        "alternatives": {"type": "array", "items": {"type": "string"}},
        "detectedLanguage": {
            "type": "object",
            "required": ["confidence", "language"],
            "properties": {"confidence": {"type": "number"}, "language": {"type": "string"}},
        },
    },
}
TRANSLATE_BATCH_OK = {
    "type": "object",
    "required": ["translatedText"],
    "properties": {"translatedText": {"type": "array", "items": {"type": "string"}}},
}
ERROR = {
    "type": "object",
    "required": ["error"],
    "properties": {"error": {"type": "string", "minLength": 1}},
    "additionalProperties": False,
}
SETTINGS = {
    "type": "object",
    "required": ["apiKeys", "charLimit"],
    "properties": {"apiKeys": {"type": "boolean"}, "charLimit": {"type": "integer"}},
}
LANGUAGES = {
    "type": "array",
    "minItems": 1,
    "items": {
        "type": "object",
        "required": ["code", "name", "targets"],
        "properties": {
            "code": {"type": "string"},
            "name": {"type": "string"},
            "targets": {"type": "array", "items": {"type": "string"}},
        },
    },
}


def text_of_len(n: int) -> str:
    """Deterministic natural-ish text of exactly n characters."""
    base = "hello world this is a boundary test "
    return (base * (n // len(base) + 1))[:n]


@pytest.fixture
def translate(cfg, http):
    def _post(payload: dict, key="__default__"):
        body = {"source": cfg.source, "target": cfg.target, **payload}
        if key == "__default__":
            body["api_key"] = cfg.api_key
        elif key is not None:
            body["api_key"] = key
        return http.post(f"{cfg.base_url}/translate", json=body, timeout=cfg.http_timeout_s)
    return _post


def assert_json(resp, status, schema):
    assert resp.status_code == status, f"expected {status}, got {resp.status_code}: {resp.text[:300]}"
    assert resp.headers.get("Content-Type", "").startswith("application/json"), resp.headers.get("Content-Type")
    validate(resp.json(), schema)


# ======================================================= guards / controls
class TestGuards:
    def test_guard_server_enforces_features_under_test(self, cfg, http):
        """[code] /frontend/settings exposes apiKeys + charLimit. Guard: if keys or the
        char limit are disabled, every negative test below would be meaningless."""
        r = http.get(f"{cfg.base_url}/frontend/settings", timeout=cfg.http_timeout_s)
        assert_json(r, 200, SETTINGS)
        s = r.json()
        assert s["apiKeys"] is True, "API keys are NOT enabled on the server (LT_API_KEYS)"
        assert s["charLimit"] == cfg.char_limit, f"server charLimit={s['charLimit']} != QE_CHAR_LIMIT={cfg.char_limit}"

    def test_languages_contract_includes_test_pair(self, cfg, http):
        """[code] /languages swagger schema. Guards the LOAD_ONLY setup."""
        r = http.get(f"{cfg.base_url}/languages", timeout=cfg.http_timeout_s)
        assert_json(r, 200, LANGUAGES)
        langs = {l["code"]: l["targets"] for l in r.json()}
        assert cfg.target in langs.get(cfg.source, []), f"{cfg.source}->{cfg.target} not loaded: {langs}"

    def test_control_valid_key_translates(self, translate):
        """[docs] api_usage: POST /translate -> {translatedText}. Positive control."""
        assert_json(translate({"q": "Good morning"}), 200, TRANSLATE_OK)


# ======================================================= API-key enforcement
MISSING, INVALID = None, "00000000-0000-0000-0000-000000000000"


class TestApiKeys:
    @pytest.mark.parametrize("key", [MISSING, INVALID], ids=["missing-key", "invalid-key"])
    def test_request_without_valid_key_is_rejected(self, translate, key):
        """[docs] installation: '--req-limit 0 + --api-keys: requests made without a
        proper API key will be rejected'. Security property: never 2xx, never a translation,
        JSON error body."""
        r = translate({"q": "Good morning"}, key=key)
        assert 400 <= r.status_code < 500, f"not rejected: {r.status_code} {r.text[:200]}"
        validate(r.json(), ERROR)
        assert "translatedText" not in r.json()

    @pytest.mark.parametrize("key", [MISSING, INVALID], ids=["missing-key", "invalid-key"])
    def test_auth_failure_uses_auth_status_code(self, translate, key):
        """[req] Gateway clients must distinguish 'bad credentials' (401/403, do not retry)
        from 'throttled' (429, retry later). [code] access_check intends 403 'Invalid API key'."""
        r = translate({"q": "Good morning"}, key=key)
        assert r.status_code in (401, 403), f"got {r.status_code}: {r.text[:200]}"


# ======================================================= payload boundaries
class TestCharLimit:
    @pytest.mark.parametrize("delta,status", [(-1, 200), (0, 200), (1, 400)],
                             ids=["limit-minus-1", "at-limit", "limit-plus-1"])
    def test_char_limit_boundary(self, cfg, translate, delta, status):
        """[code] app.py: len(text) > char_limit -> 400 'exceeds text limit'. [docs] --char-limit."""
        r = translate({"q": text_of_len(cfg.char_limit + delta)})
        assert_json(r, status, TRANSLATE_OK if status == 200 else ERROR)

    def test_char_limit_counts_characters_not_bytes(self, cfg, translate):
        """[docs] limit is in 'characters'. 2-byte UTF-8 chars at exactly the limit must pass."""
        r = translate({"q": ("ñandú " * cfg.char_limit)[: cfg.char_limit]})
        assert_json(r, 200, TRANSLATE_OK)

    def test_batch_total_size_respects_char_limit(self, cfg, translate):
        """[docs] manage_api_keys: '--char-limit 5000' = 'maximum of 5,000 characters per
        request'. Two items, each under the limit, together over it."""
        half = cfg.char_limit // 2 + 10
        r = translate({"q": [text_of_len(half), text_of_len(half)]})
        assert_json(r, 400, ERROR)

    def test_detect_respects_char_limit(self, cfg, http):
        """[req] The char limit is a gateway-wide payload guard; /detect is key-checked and
        rate-limited like /translate, so it should also cap payload size."""
        r = http.post(f"{cfg.base_url}/detect",
                      json={"q": text_of_len(cfg.char_limit * 10), "api_key": cfg.api_key},
                      timeout=cfg.http_timeout_s)
        assert_json(r, 400, ERROR)


class TestInputValidation:
    @pytest.mark.parametrize("payload", [
        {"q": ""},
        {"q": "hi", "target": "xx"},
        {"q": "hi", "format": "pdf"},
    ], ids=["empty-q", "unsupported-target", "unsupported-format"])
    def test_bad_input_returns_400_json(self, translate, payload):
        """[code] app.py translate(): explicit abort(400, ...) for each case."""
        assert_json(translate(payload), 400, ERROR)

    @pytest.mark.parametrize("payload", [
        {"q": "hi", "alternatives": "abc"},
        {"q": 12345},
    ], ids=["non-numeric-alternatives", "non-string-q"])
    def test_wrong_types_return_400_not_500(self, translate, payload):
        """[code] form-encoded path returns 400 'alternatives parameter is not a number';
        [req] client-side type errors must be 4xx, never 500 (500s page on-call)."""
        assert_json(translate(payload), 400, ERROR)


# ======================================================= per-key rate limiting
@pytest.fixture(scope="module")
def rate_limit_run(cfg, http):
    """Spend the dedicated key's quota exactly once: limit+1 sequential requests.

    Isolation: QE_RATE_LIMITED_KEY is minted fresh per run and used by nothing else,
    so its moving 1-minute window cannot leak into other tests (other tests use a
    different key = different limiter bucket) or into the next run (new key).
    """
    responses = []
    for _ in range(cfg.rl_limit + 1):
        responses.append(http.post(
            f"{cfg.base_url}/translate",
            json={"q": "hi", "source": cfg.source, "target": cfg.target, "api_key": cfg.rl_key},
            timeout=cfg.http_timeout_s,
        ))
    return responses


class TestRateLimit:
    def test_requests_up_to_limit_succeed(self, cfg, rate_limit_run):
        """[docs] manage_api_keys: 'ltmanage keys add N' = N requests per minute.
        Boundary: request limit-1 (just below) and limit (at) succeed."""
        statuses = [r.status_code for r in rate_limit_run[: cfg.rl_limit]]
        assert statuses == [200] * cfg.rl_limit, (
            f"{statuses} - if the first is 429 the key was already used: re-mint keys (run.ps1 does)")
        for r in rate_limit_run[: cfg.rl_limit]:
            validate(r.json(), TRANSLATE_OK)

    def test_request_over_limit_is_throttled(self, cfg, rate_limit_run):
        """[docs]+[code] request limit+1 -> 429 with JSON {error} (slow_down_error handler)."""
        assert_json(rate_limit_run[cfg.rl_limit], 429, ERROR)

    def test_throttled_tenant_does_not_affect_other_tenant(self, cfg, rate_limit_run, translate):
        """[docs] 'per-user limit quotas'. Multi-tenant isolation: after key A is throttled,
        key B (same client IP) must still be served."""
        assert rate_limit_run[cfg.rl_limit].status_code == 429  # precondition: A is throttled
        assert_json(translate({"q": "Good morning"}), 200, TRANSLATE_OK)

    def test_429_tells_client_when_to_retry(self, cfg, rate_limit_run):
        """[req] Enterprise requirement (RFC 6585 s4 only says MAY): a 429 must carry
        Retry-After so SDKs back off deterministically instead of hammering the gateway."""
        assert "Retry-After" in rate_limit_run[cfg.rl_limit].headers
