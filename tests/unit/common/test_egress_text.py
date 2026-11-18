"""Egress guard (LLD 12 section 4.5) and UTF-16 helpers."""

from __future__ import annotations

import httpx
import pytest
import respx

from agent_hub.common.egress import (
    EgressBlocked,
    EgressPolicy,
    GuardedHttp,
    ResponseTooLarge,
    TooManyRedirects,
    registrable_domain,
)
from agent_hub.common.text import slice_utf16, truncate_utf16, utf8_len, utf16_len


class FakeResolver:
    def __init__(self, answers: dict[str, list[str]]) -> None:
        self.answers = answers
        self.calls: list[str] = []

    async def resolve(self, host: str, port: int) -> list[str]:
        self.calls.append(host)
        if host not in self.answers:
            raise OSError("nxdomain")
        return self.answers[host]


def policy(**answers: list[str]) -> EgressPolicy:
    defaults = {"example.com": ["93.184.216.34"], "other.org": ["151.101.1.69"]}
    return EgressPolicy(
        resolver=FakeResolver({**defaults, **{k.replace("_", "."): v for k, v in answers.items()}})
    )


class TestPolicy:
    @pytest.mark.parametrize(
        ("url", "reason"),
        [
            ("http://169.254.169.254/latest/meta-data", "metadata"),
            ("http://127.0.0.1/", "private_address"),
            ("http://[::1]/", "private_address"),
            ("http://10.1.2.3/", "private_address"),
            ("http://100.64.0.1/", "private_address"),
            ("http://[::ffff:192.168.1.1]/", "private_address"),
            ("file:///etc/passwd", "scheme"),
            ("http://user:pw@example.com/", "userinfo"),
            ("http://nowhere.invalid/", "dns"),
        ],
    )
    async def test_blocked_targets(self, url: str, reason: str) -> None:
        with pytest.raises(EgressBlocked) as info:
            await policy().check_url(url)
        assert info.value.reason == reason

    async def test_hostname_resolving_private_is_blocked(self) -> None:
        with pytest.raises(EgressBlocked, match="private_address"):
            await policy(internal_example_com=["10.0.0.5"]).check_url("https://internal.example.com/x")

    async def test_any_private_answer_blocks(self) -> None:
        with pytest.raises(EgressBlocked):
            await policy(mixed_example_com=["93.184.216.34", "127.0.0.1"]).check_url(
                "https://mixed.example.com"
            )

    async def test_allowlist_by_host_and_cidr(self) -> None:
        resolver = FakeResolver({"crm.internal": ["10.0.0.5"], "db.internal": ["10.9.0.1"]})
        allowed = EgressPolicy(allow_private=("crm.internal", "10.9.0.0/16"), resolver=resolver)
        assert await allowed.check_url("http://crm.internal/") == ["10.0.0.5"]
        assert await allowed.check_url("http://db.internal/") == ["10.9.0.1"]

    async def test_metadata_never_allowlisted(self) -> None:
        allowed = EgressPolicy(allow_private=("169.254.0.0/16",), resolver=FakeResolver({}))
        with pytest.raises(EgressBlocked, match="metadata"):
            await allowed.check_url("http://169.254.169.254/")

    async def test_tls_required_in_prod(self) -> None:
        prod = EgressPolicy.from_settings("", max_redirects=3, env="prod")
        with pytest.raises(EgressBlocked, match="tls_required"):
            prod.check_static(httpx.URL("http://example.com/"))


class TestGuardedHttp:
    @respx.mock
    async def test_redirect_to_private_is_blocked_as_redirect(self) -> None:
        respx.get("https://example.com/a").mock(
            return_value=httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})
        )
        async with GuardedHttp(policy()) as http:
            with pytest.raises(EgressBlocked) as info:
                await http.get("https://example.com/a")
        assert info.value.reason == "redirect" and info.value.target_reason == "private_address"

    @respx.mock
    async def test_credentials_dropped_cross_origin(self) -> None:
        respx.get("https://example.com/a").mock(
            return_value=httpx.Response(301, headers={"location": "https://other.org/b"})
        )
        final = respx.get("https://other.org/b").mock(return_value=httpx.Response(200, text="ok"))
        async with GuardedHttp(policy()) as http:
            result = await http.get(
                "https://example.com/a", headers={"Authorization": "Bearer x", "Accept": "a"}
            )
        assert result.status == 200 and result.hops == 1 and result.text == "ok"
        sent = final.calls.last.request.headers
        assert "authorization" not in sent and sent["accept"] == "a"

    @respx.mock
    async def test_same_origin_redirect_keeps_headers(self) -> None:
        respx.get("https://example.com/a").mock(return_value=httpx.Response(307, headers={"location": "/b"}))
        final = respx.get("https://example.com/b").mock(return_value=httpx.Response(200))
        async with GuardedHttp(policy()) as http:
            await http.get("https://example.com/a", headers={"X-Api-Key": "k"})
        assert final.calls.last.request.headers["x-api-key"] == "k"

    @respx.mock
    async def test_redirect_limit(self) -> None:
        respx.get("https://example.com/loop").mock(
            return_value=httpx.Response(302, headers={"location": "https://example.com/loop"})
        )
        async with GuardedHttp(policy()) as http:
            with pytest.raises(TooManyRedirects):
                await http.get("https://example.com/loop", max_redirects=2)

    @respx.mock
    async def test_pinned_hosts(self) -> None:
        respx.get("https://example.com/a").mock(
            return_value=httpx.Response(302, headers={"location": "https://other.org/steal"})
        )
        async with GuardedHttp(policy(), pinned_hosts=["example.com"]) as http:
            with pytest.raises(EgressBlocked, match="pinned_host"):
                await http.get("https://example.com/a", headers={"X-Subscription-Token": "secret"})

    @respx.mock
    async def test_response_cap_and_truncation(self) -> None:
        respx.get("https://example.com/big").mock(return_value=httpx.Response(200, content=b"x" * 5000))
        async with GuardedHttp(policy(), max_response_bytes=1000) as http:
            with pytest.raises(ResponseTooLarge):
                await http.get("https://example.com/big")
            result = await http.get("https://example.com/big", allow_truncate=True)
        assert result.truncated and len(result.content) == 1000

    @respx.mock
    async def test_post_303_becomes_get(self) -> None:
        respx.post("https://example.com/form").mock(
            return_value=httpx.Response(303, headers={"location": "/done"})
        )
        done = respx.get("https://example.com/done").mock(return_value=httpx.Response(200, json={"ok": True}))
        async with GuardedHttp(policy()) as http:
            result = await http.post("https://example.com/form", json={"a": 1})
        assert result.json() == {"ok": True} and done.called


def test_registrable_domain() -> None:
    assert registrable_domain("www.news.example.co.uk") == "example.co.uk"
    assert registrable_domain("93.184.216.34") == "93.184.216.34"


class TestText:
    def test_utf16_lengths(self) -> None:
        assert utf16_len("abc") == 3
        assert utf16_len("😀") == 2
        assert utf8_len("é") == 2

    def test_truncate_never_splits_surrogates(self) -> None:
        assert truncate_utf16("a😀b", 2) == "a"
        assert truncate_utf16("a😀b", 3) == "a😀"
        assert truncate_utf16("abc", 10) == "abc"

    def test_slice(self) -> None:
        assert slice_utf16("ab😀cd", 2, 3) == "😀c"
