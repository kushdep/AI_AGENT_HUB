"""Executed only inside an isolated job image. Contains no Hub credentials or stores."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import sys


def files(job: dict) -> None:
    root = Path("/workspace")
    root.mkdir(exist_ok=True)
    os.chdir(root)
    for name, content in job.get("files", {}).items():
        path = Path(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("Invalid filename")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


async def run(job: dict) -> dict:
    files(job)
    if job["kind"] == "code":
        result = subprocess.run(
            [sys.executable, "-I", "-c", job["code"]],
            capture_output=True,
            timeout=job["timeout_s"],
            check=False,
        )
        limit = job["max_output_bytes"] // 2
        return {
            "exit_code": result.returncode,
            "stdout": result.stdout[:limit].decode(errors="replace"),
            "stderr": result.stderr[:limit].decode(errors="replace"),
            "truncated": len(result.stdout) + len(result.stderr) > 2 * limit,
        }
    if job["kind"] == "browser":
        from playwright.async_api import async_playwright
        from urllib.parse import urlsplit

        proxy = job["proxy_url"]
        host = urlsplit(proxy).hostname
        if not proxy or not host:
            raise ValueError("A restricted proxy is required")
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=True,
                proxy={"server": proxy},
                args=[
                    "--proxy-bypass-list=<-loopback>",
                    "--disable-quic",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE " + host,
                ],
            )
            page = await browser.new_page(service_workers="block", accept_downloads=False)
            await page.goto(job["url"], wait_until="domcontentloaded", timeout=job["timeout_s"] * 1000)
            result = {
                "url": page.url,
                "title": await page.title(),
                "text": (await page.locator("body").inner_text())[:20000],
            }
            if job.get("screenshot"):
                image = await page.screenshot(full_page=False)
                if len(image) <= 500000:
                    result["screenshot_base64"] = base64.b64encode(image).decode()
            await browser.close()
            return result
    if job["kind"] == "mcp":
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        command = job["command"]
        async with stdio_client(StdioServerParameters(command=command[0], args=command[1:], env={})) as (
            read,
            write,
        ):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(
                    job["tool"], job["arguments"], read_timeout_seconds=job["timeout_s"]
                )
                return result.model_dump(mode="json", by_alias=True)
    raise ValueError("Unknown job type")


if __name__ == "__main__":
    data = (
        Path("/input/job.json").read_text()
        if Path("/input/job.json").exists()
        else sys.stdin.read(2 * 1024 * 1024)
    )
    output = asyncio.run(run(json.loads(data)))
    encoded = json.dumps(output, ensure_ascii=False)
    if len(encoded.encode()) > 1048576:
        raise ValueError("Output too large")
    print(encoded)
