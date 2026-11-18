"""Subscription URL rules (LLD 17 section 7); DNS is checked again at send time."""

from __future__ import annotations

import httpx

from agent_hub.common.egress import EgressBlocked, EgressPolicy
from agent_hub.common.errors import WebhookUrlBlocked, WebhookUrlInvalid


def _allowlisted(policy: EgressPolicy, host: str, port: int | None) -> bool:
    entries = policy.allow_private
    return host.lower() in entries or (port is not None and f"{host.lower()}:{port}" in entries)


def check_static(url: str, policy: EgressPolicy) -> httpx.URL:
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise WebhookUrlInvalid("The webhook URL is not valid.") from exc
    if not parsed.host:
        raise WebhookUrlInvalid("The webhook URL needs a host.")
    if parsed.userinfo:
        raise WebhookUrlInvalid("The webhook URL must not contain credentials.")
    allowlisted = _allowlisted(policy, parsed.host, parsed.port)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and allowlisted):
        raise WebhookUrlInvalid("Webhook URLs must use https.")
    if parsed.port not in (None, 443) and not allowlisted:
        raise WebhookUrlInvalid("Webhook URLs must use port 443 unless the host is allowlisted.")
    if parsed.fragment:
        raise WebhookUrlInvalid("Webhook URLs must not contain a fragment.")
    return parsed


async def validate_url(url: str, policy: EgressPolicy) -> str:
    parsed = check_static(url, policy)
    try:
        await policy.resolve_checked(parsed.host, parsed.port or 443)
    except EgressBlocked as exc:
        raise WebhookUrlBlocked(
            "The webhook URL resolves to a blocked address.", details={"reason": exc.reason}
        ) from exc
    return str(parsed)
