"""SearchService orchestrates config, runtime, and normalization."""

from __future__ import annotations

from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.search.config import SearchConfig
from agent_hub.tools.search.contracts import SearchArgs
from agent_hub.tools.search.credentials import SearchCredentials
from agent_hub.tools.search.output import normalize_web_search_output
from agent_hub.tools.search.runtime import run_web_search


class SearchService:
    async def search(self, args: SearchArgs, ctx: ToolExecContext) -> dict:
        config = SearchConfig.from_settings(ctx.tenant_settings)
        credentials = SearchCredentials(ctx, config)
        payload, provider, cached = await run_web_search(args, ctx, config, credentials)
        output = normalize_web_search_output(payload, provider=provider, query=args.query)
        if cached and output.get("kind") != "error":
            output["cached"] = True
        ctx.report(provider=provider, cache_state="hit" if cached else "miss")
        return output
