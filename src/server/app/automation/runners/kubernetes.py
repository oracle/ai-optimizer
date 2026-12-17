"""Kubernetes Job runner for a dedicated, operator-isolated sandbox namespace."""

import asyncio
import base64
import json
import os
import re
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx

from server.app.automation.telemetry import operation
from server.app.database.sql import execute_sql

from ..schemas import ExecutionLimits
from .base import RunnerError, RunnerOutputLimit, RunnerRequest, RunnerResult, log_sink, validate_request

_NAME = re.compile(r"aio-sandbox-[0-9a-f]{32}\Z")
_WRAPPER = r"""
import base64, json, os, selectors, subprocess, sys, threading
p=json.load(open('/aio-input/request.json'))
c=subprocess.Popen(p['command'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,cwd='/workspace')
def write():
    try:
        c.stdin.write(base64.b64decode(p['stdin'])); c.stdin.close()
    except BrokenPipeError: pass
threading.Thread(target=write,daemon=True).start()
s=selectors.DefaultSelector()
s.register(c.stdout,selectors.EVENT_READ,'stdout'); s.register(c.stderr,selectors.EVENT_READ,'stderr')
n=0
while s.get_map():
    for key,_ in s.select(1):
        data=os.read(key.fileobj.fileno(),32768)
        if not data:
            s.unregister(key.fileobj); continue
        n+=len(data)
        if n>p['output_limit']:
            c.kill(); print(json.dumps({'error':'output_limit'}),flush=True); sys.exit(1)
        print(json.dumps({'stream':key.data,'data':base64.b64encode(data).decode()}),flush=True)
print(json.dumps({'exit':c.wait()}),flush=True)
"""


class KubernetesRunner:
    """Execute Jobs with no service token or host access in a dedicated namespace."""

    def __init__(
        self,
        maxima: ExecutionLimits,
        namespace: str,
        pod_pids_limit: int,
        node_label: str,
        *,
        api_url: str | None = None,
        token_path: str = "/var/run/secrets/kubernetes.io/serviceaccount/token",
        ca_path: str = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt",
    ) -> None:
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", namespace) or not node_label:
            raise RunnerError("A dedicated Kubernetes sandbox namespace and node label are required")
        self.maxima, self.namespace, self.pod_pids_limit, self.node_label = (
            maxima,
            namespace,
            pod_pids_limit,
            node_label,
        )
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
        port = os.environ.get("KUBERNETES_SERVICE_PORT_HTTPS", "443")
        self.api_url = api_url or f"https://{host}:{port}"
        self.token_path, self.ca_path = token_path, ca_path
        self._requests: dict[str, RunnerRequest] = {}

    def _client(self) -> httpx.AsyncClient:
        try:
            token = Path(self.token_path).read_text().strip()
        except OSError as exc:
            raise RunnerError("Kubernetes worker credentials are unavailable") from exc
        return httpx.AsyncClient(
            base_url=self.api_url,
            headers={"Authorization": f"Bearer {token}"},
            verify=self.ca_path,
            timeout=30,
            trust_env=False,
        )

    @staticmethod
    def _name(handle: str) -> str:
        if not _NAME.fullmatch(handle):
            raise RunnerError("Invalid Kubernetes sandbox handle")
        return handle

    def job_spec(self, name: str, request: RunnerRequest) -> dict:
        limits = request.profile.limits
        labels = {
            "app.kubernetes.io/component": "automation-sandbox",
            "aio-run": request.run_id.hex,
            "aio-job": request.job_id.hex,
            "aio-step": request.step_id.hex,
            "aio-attempt": request.attempt_id.hex,
        }
        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": name, "labels": labels},
            "spec": {
                "backoffLimit": 0,
                "activeDeadlineSeconds": limits.timeout_seconds,
                "template": {
                    "metadata": {"labels": labels},
                    "spec": {
                        "restartPolicy": "Never",
                        "terminationGracePeriodSeconds": 1,
                        "automountServiceAccountToken": False,
                        "nodeSelector": {self.node_label: "true"},
                        "securityContext": {
                            "runAsNonRoot": True,
                            "runAsUser": 65532,
                            "fsGroup": 65532,
                            "seccompProfile": {"type": "RuntimeDefault"},
                        },
                        "containers": [
                            {
                                "name": "sandbox",
                                "image": request.profile.image,
                                "imagePullPolicy": "IfNotPresent",
                                "env": [{"name": "PATH", "value": "/usr/local/bin:/usr/bin:/bin"}],
                                "command": ["python3", "-I", "-u", "-c", _WRAPPER],
                                "securityContext": {
                                    "allowPrivilegeEscalation": False,
                                    "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]},
                                },
                                "resources": {
                                    "limits": {
                                        "cpu": str(limits.cpu),
                                        "memory": f"{limits.memory_mb}Mi",
                                        "ephemeral-storage": f"{limits.workspace_mb + 64}Mi",
                                    }
                                },
                                "volumeMounts": [
                                    {"name": "input", "mountPath": "/aio-input", "readOnly": True},
                                    {"name": "workspace", "mountPath": "/workspace"},
                                    {"name": "tmp", "mountPath": "/tmp"},
                                ],
                            }
                        ],
                        "volumes": [
                            {"name": "input", "secret": {"secretName": name, "defaultMode": 0o444}},
                            {
                                "name": "workspace",
                                "emptyDir": {"medium": "Memory", "sizeLimit": f"{limits.workspace_mb}Mi"},
                            },
                            {"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}},
                        ],
                    },
                },
            },
        }

    @operation("runner.kubernetes.create")
    async def create(self, request: RunnerRequest) -> str:
        validate_request(request, self.maxima)
        if request.profile.runner != "kubernetes" or request.profile.secret_references:
            raise RunnerError("Unsupported Kubernetes sandbox profile")
        if self.pod_pids_limit < 1 or self.pod_pids_limit > request.profile.limits.processes:
            raise RunnerError("Sandbox node process limit exceeds the profile limit")
        name = f"aio-sandbox-{request.run_id.hex}"
        payload = json.dumps(
            {
                "command": request.command,
                "stdin": base64.b64encode(request.stdin).decode(),
                "output_limit": request.profile.limits.output_mb * 1024 * 1024,
            }
        ).encode()
        if len(payload) > 700_000:
            raise RunnerError("Kubernetes sandbox input exceeds the supported limit")
        secret: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name},
            "type": "Opaque",
            "data": {"request.json": base64.b64encode(payload).decode()},
        }
        async with self._client() as client:
            response = await client.post(
                f"/apis/batch/v1/namespaces/{self.namespace}/jobs", json=self.job_spec(name, request)
            )
            response.raise_for_status()
            try:
                uid = response.json()["metadata"]["uid"]
                secret["metadata"]["ownerReferences"] = [
                    {"apiVersion": "batch/v1", "kind": "Job", "name": name, "uid": uid}
                ]
                response = await client.post(f"/api/v1/namespaces/{self.namespace}/secrets", json=secret)
                response.raise_for_status()
            except BaseException:
                await client.delete(f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{name}")
                raise
        self._requests[name] = request
        return name

    async def execute(self, handle: str, request: RunnerRequest) -> RunnerResult:
        try:
            return await self._execute(handle, request)
        except BaseException:
            # Suspend the Job to stop execution while keeping its record until publication.
            if self._requests.get(handle) != request:
                raise
            try:
                async with self._client() as client:
                    response = await client.patch(
                        f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{self._name(handle)}",
                        json={"spec": {"suspend": True}},
                        headers={"Content-Type": "application/merge-patch+json"},
                    )
                    if response.status_code != 404:
                        response.raise_for_status()
            except Exception:
                pass
            raise

    async def _execute(self, handle: str, request: RunnerRequest) -> RunnerResult:
        self._name(handle)
        if self._requests.get(handle) != request:
            raise RunnerError("Sandbox request does not match its creation request")
        stdout, stderr, result = bytearray(), bytearray(), None
        async with asyncio.timeout(request.profile.limits.timeout_seconds):
            async with self._client() as client:
                pod = None
                while pod is None:
                    response = await client.get(
                        f"/api/v1/namespaces/{self.namespace}/pods", params={"labelSelector": f"job-name={handle}"}
                    )
                    response.raise_for_status()
                    items = response.json().get("items", [])
                    if items and items[0].get("status", {}).get("phase") in {"Running", "Succeeded", "Failed"}:
                        pod = items[0]["metadata"]["name"]
                    else:
                        await asyncio.sleep(0.5)
                async with client.stream(
                    "GET",
                    f"/api/v1/namespaces/{self.namespace}/pods/{pod}/log",
                    params={"follow": "true"},
                    timeout=httpx.Timeout(30, read=None),
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        try:
                            frame = json.loads(line)
                            if frame.get("error") == "output_limit":
                                raise RunnerOutputLimit("Sandbox output exceeds the configured limit")
                            if "exit" in frame:
                                result = int(frame["exit"])
                            elif frame.get("stream") in {"stdout", "stderr"}:
                                chunk = base64.b64decode(frame["data"], validate=True)
                                target = stdout if frame["stream"] == "stdout" else stderr
                                target.extend(chunk)
                                if len(stdout) + len(stderr) > request.profile.limits.output_mb * 1024 * 1024:
                                    raise RunnerOutputLimit("Sandbox output exceeds the configured limit")
                                sink = log_sink.get()
                                if target is stderr and sink:
                                    await sink(request.run_id, chunk.decode("utf-8", errors="replace"))
                        except (ValueError, KeyError, TypeError) as exc:
                            raise RunnerError("Invalid Kubernetes sandbox output") from exc
        if result is None:
            raise RunnerError("Kubernetes sandbox ended without an exit status")
        return RunnerResult(result, bytes(stdout), bytes(stderr))

    async def cancel(self, handle: str) -> None:
        async with self._client() as client:
            response = await client.delete(
                f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{self._name(handle)}",
                params={"propagationPolicy": "Foreground"},
            )
            if response.status_code != 404:
                response.raise_for_status()

    async def cleanup(self, handle: str) -> None:
        await self.cancel(handle)
        async with self._client() as client:
            response = await client.delete(f"/api/v1/namespaces/{self.namespace}/secrets/{self._name(handle)}")
            if response.status_code != 404:
                response.raise_for_status()
        self._requests.pop(handle, None)

    async def reconcile(self, conn) -> int:
        """Remove only sandbox resources whose Oracle attempt has become terminal."""
        async with self._client() as client:
            response = await client.get(
                f"/apis/batch/v1/namespaces/{self.namespace}/jobs",
                params={"labelSelector": "app.kubernetes.io/component=automation-sandbox"},
            )
            response.raise_for_status()
            resources = response.json().get("items", [])
        removed = 0
        for resource in resources:
            metadata = resource.get("metadata", {})
            labels = metadata.get("labels", {})
            name = metadata.get("name", "")
            try:
                job_id = UUID(hex=labels["aio-job"])
                step_id = UUID(hex=labels["aio-step"])
                attempt_id = UUID(hex=labels["aio-attempt"])
                self._name(name)
            except (KeyError, TypeError, ValueError, RunnerError):
                continue
            rows = await execute_sql(
                conn,
                "SELECT a.status FROM aio_job_attempts a JOIN aio_job_steps s ON s.step_id=a.step_id "
                "WHERE a.attempt_id=:attempt AND s.step_id=:step AND s.job_id=:job",
                {"attempt": attempt_id.bytes, "step": step_id.bytes, "job": job_id.bytes},
                max_rows=1,
            )
            if rows and str(rows[0][0]).upper() in {"SUCCEEDED", "FAILED", "INTERRUPTED", "CANCELLED"}:
                await self.cleanup(name)
                removed += 1
        return removed
