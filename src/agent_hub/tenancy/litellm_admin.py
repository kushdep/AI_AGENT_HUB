"""LiteLLM admin API client: teams and virtual keys (LLD 01 section 4.6).

Uses the LiteLLM master key; only the api process calls it, from admin endpoints.
Retries 3 times (0.5 s, 1 s, 2 s) on network errors and 5xx.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from agent_hub.common.errors import LlmProvisioningFailed

RETRY_DELAYS_S = (0.5, 1.0, 2.0)


class LiteLLMAdmin:
    def __init__(
        self,
        base_url: str,
        admin_key: str | None,
        *,
        http: httpx.AsyncClient | None = None,
        retry_delays: tuple[float, ...] = RETRY_DELAYS_S,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._admin_key = admin_key
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5))
        self._delays = retry_delays

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        if not self._admin_key:
            raise LlmProvisioningFailed("HUB_LITELLM_ADMIN_KEY is not configured.")
        headers = {"Authorization": f"Bearer {self._admin_key}"}
        last_error: str = ""
        for attempt in range(len(self._delays) + 1):
            try:
                response = await self._http.request(method, self._base_url + path, headers=headers, **kwargs)
            except httpx.TransportError as exc:
                last_error = type(exc).__name__
            else:
                if response.status_code < 500:
                    if response.status_code >= 400:
                        raise LlmProvisioningFailed(
                            f"LiteLLM {path} returned {response.status_code}.",
                            details={"status": response.status_code},
                        )
                    return response.json() if response.content else {}
                last_error = f"HTTP {response.status_code}"
            if attempt < len(self._delays):
                await asyncio.sleep(self._delays[attempt])
        raise LlmProvisioningFailed(f"LiteLLM {path} failed: {last_error}.")

    async def find_team(self, team_alias: str) -> str | None:
        data = await self._call("GET", "/team/list")
        teams = data if isinstance(data, list) else data.get("teams", [])
        for team in teams:
            if team.get("team_alias") == team_alias:
                return str(team["team_id"])
        return None

    async def create_team(
        self,
        team_alias: str,
        *,
        max_budget: float | None,
        budget_duration: str | None,
        metadata: dict[str, Any],
    ) -> str:
        body: dict[str, Any] = {"team_alias": team_alias, "metadata": metadata}
        if max_budget is not None:
            body["max_budget"] = max_budget
        if budget_duration:
            body["budget_duration"] = budget_duration
        data = await self._call("POST", "/team/new", json=body)
        return str(data["team_id"])

    async def generate_key(
        self,
        *,
        team_id: str,
        key_alias: str,
        models: list[str],
        metadata: dict[str, Any],
        max_budget: float | None = None,
    ) -> str:
        body: dict[str, Any] = {
            "team_id": team_id,
            "key_alias": key_alias,
            "models": models,
            "metadata": metadata,
        }
        if max_budget is not None:
            body["max_budget"] = max_budget
        data = await self._call("POST", "/key/generate", json=body)
        return str(data["key"])

    async def find_key_by_alias(self, key_alias: str) -> str | None:
        """Returns the key token (hash) for an alias, used to adopt keys created before a crash."""
        data = await self._call(
            "GET", "/key/list", params={"key_alias": key_alias, "return_full_object": "true"}
        )
        for key in data.get("keys", []):
            if isinstance(key, dict) and key.get("key_alias") == key_alias:
                return str(key.get("token") or key.get("key"))
        return None

    async def regenerate_key(self, key: str, *, grace_period: str | None = "10m") -> str:
        body = {"grace_period": grace_period} if grace_period else {}
        data = await self._call("POST", f"/key/{key}/regenerate", json=body)
        return str(data["key"])

    async def delete_key(self, key: str) -> None:
        await self._call("POST", "/key/delete", json={"keys": [key]})
