from __future__ import annotations

from datetime import UTC, datetime

import pytest

from agent_hub.common.cache import TTLCache
from agent_hub.common.crypto import CryptoError, Encrypted, KeyRing
from agent_hub.common.errors import NotFound, RateLimited, ValidationError
from agent_hub.common.ids import is_valid_id, new_id
from agent_hub.common.jsonutil import canonical_json, request_hash
from agent_hub.common.pagination import Cursor, CursorCodec, clamp_limit
from agent_hub.common.request_id import resolve_request_id
from agent_hub.common.run_types import USAGE_RESET, add_usage, empty_usage
from agent_hub.common.time import from_ms, to_rfc3339


class TestIds:
    def test_new_id_has_prefix_and_ulid(self) -> None:
        value = new_id("run")
        assert is_valid_id(value, "run")
        assert not is_valid_id(value, "ses")
        assert value == value.lower()

    def test_unknown_prefix_rejected(self) -> None:
        with pytest.raises(ValueError):
            new_id("xyz")

    def test_ids_sort_by_creation(self) -> None:
        ids = [new_id("run") for _ in range(50)]
        assert ids == sorted(ids)


class TestTime:
    def test_rfc3339_milliseconds_and_z(self) -> None:
        value = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
        assert to_rfc3339(value) == "2026-01-02T03:04:05.678Z"

    def test_naive_treated_as_utc(self) -> None:
        assert to_rfc3339(datetime(2026, 1, 1)) == "2026-01-01T00:00:00.000Z"
        assert to_rfc3339(None) is None

    def test_from_ms_round_trip(self) -> None:
        assert to_rfc3339(from_ms(1_700_000_000_123)) == "2023-11-14T22:13:20.123Z"


class TestRequestId:
    def test_valid_value_kept(self) -> None:
        result = resolve_request_id("gw-123:abc.DEF_4")
        assert result.request_id == "gw-123:abc.DEF_4"
        assert not result.generated and result.rejected_preview is None

    def test_missing_value_generated(self) -> None:
        result = resolve_request_id(None)
        assert result.generated and is_valid_id(result.request_id, "req")
        assert result.rejected_preview is None

    @pytest.mark.parametrize("raw", ["has space", "x" * 129, "bad\nnewline", "ünïcode"])
    def test_malformed_value_replaced_with_preview(self, raw: str) -> None:
        result = resolve_request_id(raw)
        assert result.generated and result.request_id != raw
        assert result.rejected_preview is not None
        assert len(result.rejected_preview) <= 32
        assert result.rejected_preview.isprintable()


class TestErrors:
    def test_envelope_shape(self) -> None:
        error = NotFound("run", "run_1")
        assert error.status == 404
        assert error.envelope("req_1") == {
            "error": {
                "code": "RUN_NOT_FOUND",
                "message": "Run run_1 was not found.",
                "request_id": "req_1",
                "details": {},
            }
        }

    def test_rate_limited_sets_retry_after(self) -> None:
        error = RateLimited("slow down", retry_after_s=7)
        assert error.headers == {"Retry-After": "7"}
        assert error.status == 429


class TestJson:
    def test_canonical_json_is_order_independent(self) -> None:
        assert canonical_json({"b": 1, "a": [1, 2]}) == canonical_json({"a": [1, 2], "b": 1})
        assert request_hash({"a": 1}) != request_hash({"a": 2})


class TestCrypto:
    def test_round_trip_and_aad(self) -> None:
        ring = KeyRing.parse(KeyRing.generate_spec("k1"))
        sealed = ring.encrypt(b"sk-secret", aad=b"ten:agt")
        assert sealed.kek_id == "k1"
        assert ring.decrypt(sealed, aad=b"ten:agt") == b"sk-secret"
        with pytest.raises(CryptoError):
            ring.decrypt(sealed, aad=b"other")

    def test_rotation_old_key_still_decrypts(self) -> None:
        old_spec = KeyRing.generate_spec("k1")
        old = KeyRing.parse(old_spec)
        sealed = old.encrypt(b"value")
        rotated = KeyRing.parse(f"{KeyRing.generate_spec('k2')},{old_spec}")
        assert rotated.active_id == "k2"
        assert rotated.decrypt(sealed) == b"value"
        assert rotated.encrypt(b"x").kek_id == "k2"

    def test_tampering_detected(self) -> None:
        ring = KeyRing.parse(KeyRing.generate_spec())
        sealed = ring.encrypt(b"value")
        tampered = Encrypted(sealed.kek_id, sealed.blob[:-1] + bytes([sealed.blob[-1] ^ 1]))
        with pytest.raises(CryptoError):
            ring.decrypt(tampered)

    @pytest.mark.parametrize("spec", ["", "nokey", "k1:not-base64!", "k1:c2hvcnQ="])
    def test_bad_specs_rejected(self, spec: str) -> None:
        with pytest.raises(CryptoError):
            KeyRing.parse(spec)


class TestPagination:
    def test_round_trip(self) -> None:
        codec = CursorCodec(b"secret")
        token = codec.encode("ten_a", Cursor(id="run_1"))
        assert codec.decode("ten_a", token) == Cursor(id="run_1")

    def test_cursor_bound_to_tenant(self) -> None:
        codec = CursorCodec(b"secret")
        token = codec.encode("ten_a", Cursor(id="run_1"))
        with pytest.raises(ValidationError):
            codec.decode("ten_b", token)

    @pytest.mark.parametrize("token", ["garbage", "abc.def", ""])
    def test_garbage_rejected(self, token: str) -> None:
        with pytest.raises(ValidationError):
            CursorCodec(b"secret").decode("ten_a", token)

    def test_clamp_limit(self) -> None:
        assert clamp_limit(None) == 50
        assert clamp_limit(200) == 200
        for bad in (0, 201):
            with pytest.raises(ValidationError):
                clamp_limit(bad)


class TestTTLCache:
    def test_expiry_and_lru(self) -> None:
        now = [0.0]
        cache: TTLCache[str, int] = TTLCache(maxsize=2, ttl_s=10, clock=lambda: now[0])
        cache.put("a", 1)
        cache.put("b", 2)
        assert cache.get("a") == 1
        cache.put("c", 3)  # evicts least recently used: b
        assert cache.get("b") is None
        now[0] = 11
        assert cache.get("a") is None


class TestUsage:
    def test_add_usage_accumulates(self) -> None:
        total = add_usage(
            empty_usage(), {"input_tokens": 3, "output_tokens": 2, "cost_usd": 0.5, "llm_calls": 1}
        )
        total = add_usage(total, {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.25, "llm_calls": 1})
        assert total["input_tokens"] == 4 and total["output_tokens"] == 3
        assert total["llm_calls"] == 2 and total["cost_usd"] == pytest.approx(0.75)

    def test_reset_sentinel_zeroes(self) -> None:
        total = add_usage(empty_usage(), {"input_tokens": 9, "llm_calls": 1})
        assert add_usage(total, USAGE_RESET) == empty_usage()
