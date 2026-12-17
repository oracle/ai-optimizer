"""Operator-configured sandbox runner policy."""

from server.app.core.settings import settings

from ..schemas import ExecutionLimits, ExecutionProfileDefinition
from .base import Runner, RunnerError
from .local import PodmanRunner


def local_runner(profile: ExecutionProfileDefinition) -> PodmanRunner:
    if not settings.automation_local_runner_enabled:
        raise RunnerError("Local sandbox execution is disabled")
    if profile.runner != "local" or profile.network != "disabled" or profile.secret_references:
        raise RunnerError("The configured sandbox profile is not supported by the local runner")
    maxima = ExecutionLimits(
        cpu=settings.automation_sandbox_max_cpu,
        memory_mb=settings.automation_sandbox_max_memory_mb,
        processes=settings.automation_sandbox_max_processes,
        workspace_mb=settings.automation_sandbox_max_workspace_mb,
        timeout_seconds=settings.automation_sandbox_max_timeout_seconds,
        output_mb=settings.automation_sandbox_max_output_mb,
    )
    for field in type(maxima).model_fields:
        if getattr(profile.limits, field) > getattr(maxima, field):
            raise RunnerError(f"Sandbox {field} exceeds the configured maximum")
    return PodmanRunner(maxima)


def configured_runner(profile: ExecutionProfileDefinition) -> Runner:
    if profile.runner == "local":
        return local_runner(profile)
    from .kubernetes import KubernetesRunner  # noqa: PLC0415

    if not settings.automation_kubernetes_runner_enabled or not settings.automation_kubernetes_network_enforced:
        raise RunnerError("Kubernetes sandbox execution requires an enabled, isolated network policy")
    if (
        settings.automation_kubernetes_restricted_namespace
        and settings.automation_kubernetes_restricted_namespace == settings.automation_kubernetes_isolated_namespace
    ):
        raise RunnerError("Isolated and restricted sandbox namespaces must differ")
    namespace = (
        settings.automation_kubernetes_isolated_namespace
        if profile.network == "disabled"
        else settings.automation_kubernetes_restricted_namespace
    )
    if profile.secret_references:
        raise RunnerError("Kubernetes sandbox secret references are not configured")
    maxima = ExecutionLimits(
        cpu=settings.automation_sandbox_max_cpu,
        memory_mb=settings.automation_sandbox_max_memory_mb,
        processes=settings.automation_sandbox_max_processes,
        workspace_mb=settings.automation_sandbox_max_workspace_mb,
        timeout_seconds=settings.automation_sandbox_max_timeout_seconds,
        output_mb=settings.automation_sandbox_max_output_mb,
    )
    for field in type(maxima).model_fields:
        if getattr(profile.limits, field) > getattr(maxima, field):
            raise RunnerError(f"Sandbox {field} exceeds the configured maximum")
    if (
        settings.automation_kubernetes_pod_pids_limit < 1
        or settings.automation_kubernetes_pod_pids_limit > profile.limits.processes
    ):
        raise RunnerError("Sandbox node process limit exceeds the profile limit")
    return KubernetesRunner(
        maxima, namespace, settings.automation_kubernetes_pod_pids_limit, settings.automation_kubernetes_node_label
    )
