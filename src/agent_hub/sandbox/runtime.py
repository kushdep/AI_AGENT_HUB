from __future__ import annotations

import asyncio
import json
import secrets
import shutil
from typing import Any

import httpx

from agent_hub.common.egress import EgressPolicy
from agent_hub.sandbox.workspaces import Workspaces
from agent_hub.tools.errors import ToolFailure, unavailable

OUTPUT_LIMIT = 1048576


async def bounded_output(reader: asyncio.StreamReader, limit: int = OUTPUT_LIMIT) -> bytes:
    data = bytearray()
    while chunk := await reader.read(8192):
        data.extend(chunk)
        if len(data) > limit:
            raise ToolFailure("TOOL_RESULT_TOO_LARGE", "Sandbox output exceeded its limit.")
    return bytes(data)


class DockerBackend:
    def __init__(self, settings: Any) -> None:
        self.settings = settings
        if settings.sandbox_runtime not in {"runsc", "kata-runtime"}:
            raise ValueError("A configured gVisor or Kata runtime is required")
        self.workspaces = Workspaces(settings.sandbox_workspace_root)

    async def run(self, tenant: str, job: dict[str, Any], image: str) -> dict[str, Any]:
        network = self.settings.sandbox_browser_network if job["kind"] == "browser" else "none"
        if job["kind"] == "browser" and (not network or not self.settings.sandbox_proxy_url):
            raise unavailable("Browser execution requires a restricted network and egress proxy.")
        workspace = self.workspaces.create(tenant)
        name = "hub-sbx-" + secrets.token_hex(12)
        try:
            self.workspaces.write_files(workspace, job.pop("files", {}))
        except BaseException:
            shutil.rmtree(workspace)
            raise
        args = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--runtime",
            self.settings.sandbox_runtime,
            "--network",
            network,
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit",
            "128",
            "--memory",
            str(self.settings.sandbox_memory_mb) + "m",
            "--cpus",
            "1",
            "--user",
            "10001:10001",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=128m",  # noqa: S108 - private container tmpfs
            "--mount",
            f"type=bind,source={workspace},target=/workspace",
            "--workdir",
            "/workspace",
            "-i",
            "--entrypoint",
            "python",
            image,
            "-I",
            "/opt/hub/runner.py",
        ]
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            assert proc.stdin and proc.stdout and proc.stderr
            proc.stdin.write(json.dumps(job).encode())
            await proc.stdin.drain()
            proc.stdin.close()
            async with asyncio.timeout(job["timeout_s"] + 10):
                out, _err, _ = await asyncio.gather(
                    bounded_output(proc.stdout), bounded_output(proc.stderr), proc.wait()
                )
            if proc.returncode:
                raise ToolFailure("SANDBOX_FAILED", f"Sandbox exited with code {proc.returncode}.")
            result = json.loads(out)
            if not isinstance(result, dict):
                raise ToolFailure("SANDBOX_FAILED", "Invalid sandbox result.")
            return result
        finally:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
            with __import__("contextlib").suppress(Exception):
                cleanup = await asyncio.create_subprocess_exec(
                    "docker",
                    "rm",
                    "-f",
                    name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                async with asyncio.timeout(5):
                    await cleanup.wait()
            shutil.rmtree(workspace)


class KubernetesBackend:
    def __init__(self, settings: Any, http: Any = None) -> None:
        self.settings = settings
        if settings.sandbox_runtime_class not in {"gvisor", "runsc", "kata"}:
            raise ValueError("A configured gVisor or Kata runtime class is required")
        self.http = http

    async def run(self, tenant: str, job: dict[str, Any], image: str) -> dict[str, Any]:
        import hashlib

        settings = self.settings
        if job["kind"] == "browser" and not settings.sandbox_proxy_url:
            raise unavailable("Browser execution requires a restricted egress proxy.")
        token = (await asyncio.to_thread(settings.kubernetes_token_path.read_text)).strip()
        base = settings.kubernetes_api_url.rstrip("/") + "/api/v1/namespaces/" + settings.sandbox_namespace
        name = "hub-sbx-" + secrets.token_hex(12)
        labels = {
            "app.kubernetes.io/name": "hub-sandbox",
            "hub/job": name,
            "hub/tenant": hashlib.sha256(tenant.encode()).hexdigest()[:32],
            "hub/network": "browser" if job["kind"] == "browser" else "none",
        }
        config = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": name},
            "data": {"job.json": json.dumps(job)},
        }
        pod = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": name, "labels": labels},
            "spec": {
                "automountServiceAccountToken": False,
                "restartPolicy": "Never",
                "runtimeClassName": settings.sandbox_runtime_class,
                "activeDeadlineSeconds": job["timeout_s"] + 10,
                "enableServiceLinks": False,
                "securityContext": {
                    "runAsNonRoot": True,
                    "runAsUser": 10001,
                    "runAsGroup": 10001,
                    "fsGroup": 10001,
                },
                "containers": [
                    {
                        "name": "job",
                        "image": image,
                        "imagePullPolicy": "IfNotPresent",
                        "command": ["python", "-I", "/opt/hub/runner.py"],
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]},
                            "seccompProfile": {"type": "RuntimeDefault"},
                        },
                        "resources": {
                            "limits": {"cpu": "1", "memory": str(settings.sandbox_memory_mb) + "Mi"}
                        },
                        "volumeMounts": [
                            {"name": "input", "mountPath": "/input", "readOnly": True},
                            {"name": "workspace", "mountPath": "/workspace"},
                            {"name": "tmp", "mountPath": "/tmp"},  # noqa: S108 - per-pod emptyDir
                        ],
                    }
                ],
                "volumes": [
                    {"name": "input", "configMap": {"name": name}},
                    {"name": "workspace", "emptyDir": {"sizeLimit": "128Mi"}},
                    {"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": "128Mi"}},
                ],
            },
        }
        owned = self.http is None
        client = self.http or httpx.AsyncClient(
            verify=str(settings.kubernetes_ca_path), timeout=10, trust_env=False
        )
        headers = {"Authorization": "Bearer " + token}
        try:
            (await client.post(base + "/configmaps", headers=headers, json=config)).raise_for_status()
            (await client.post(base + "/pods", headers=headers, json=pod)).raise_for_status()
            async with asyncio.timeout(job["timeout_s"] + 20):
                while True:
                    response = await client.get(base + "/pods/" + name, headers=headers)
                    response.raise_for_status()
                    phase = response.json().get("status", {}).get("phase")
                    if phase in {"Succeeded", "Failed"}:
                        break
                    await asyncio.sleep(0.2)
            if phase != "Succeeded":
                raise ToolFailure("SANDBOX_FAILED", "The isolated job did not succeed.")
            response = await client.get(base + "/pods/" + name + "/log", headers=headers)
            response.raise_for_status()
            if len(response.content) > OUTPUT_LIMIT:
                raise ToolFailure("TOOL_RESULT_TOO_LARGE", "Sandbox output exceeded its limit.")
            result = response.json()
            if not isinstance(result, dict):
                raise ToolFailure("SANDBOX_FAILED", "Invalid sandbox result.")
            return result
        finally:
            for resource in ("pods", "configmaps"):
                with __import__("contextlib").suppress(Exception):
                    await client.delete(base + "/" + resource + "/" + name, headers=headers)
            if owned:
                await client.aclose()


class SandboxService:
    def __init__(self, settings: Any, store: Any, backend: Any = None) -> None:
        self.settings, self.store = settings, store
        self.backend = backend or (
            DockerBackend(settings)
            if settings.sandbox_backend == "docker"
            else KubernetesBackend(settings)
            if settings.sandbox_backend == "kubernetes"
            else None
        )

    async def execute(self, name: str, args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        if self.backend is None:
            raise unavailable("An isolated execution backend has not been configured.")
        image = self.settings.sandbox_browser_image if name == "web.browser" else self.settings.sandbox_image
        if not image or (self.settings.env == "prod" and "@sha256:" not in image):
            raise unavailable("Configure a pinned sandbox image before execution.")
        job = {
            "timeout_s": min(int(args.get("timeout_s", 30)), self.settings.sandbox_timeout_s),
            "max_output_bytes": OUTPUT_LIMIT,
            "files": args.get("files", {}),
        }
        if name == "code.exec":
            job |= {"kind": "code", "code": args["code"]}
        elif name == "web.browser":
            await EgressPolicy().check_url(args["url"])
            job |= {
                "kind": "browser",
                "url": args["url"],
                "screenshot": bool(args.get("screenshot")),
                "proxy_url": self.settings.sandbox_proxy_url,
            }
        elif name == "sandbox.mcp_call":
            server = await self.store.get("sandbox_servers", ctx.tenant_id, args["server_id"])
            job |= {
                "kind": "mcp",
                "command": server["command"],
                "tool": args["tool"],
                "arguments": args.get("arguments", {}),
            }
        else:
            raise unavailable("This tool has no isolated execution handler.")
        Workspaces.validate_files(job["files"])
        if len(json.dumps(job).encode()) > 512 * 1024:
            raise ToolFailure("TOOL_ARGS_INVALID", "Sandbox input exceeds 512 KiB.")
        return await self.backend.run(ctx.tenant_id, job, image)
