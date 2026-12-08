"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Tests for local chart dependency resolution in opentofu/cfgmgt/apply.py.
"""
# spell-checker: disable

import importlib.util
from pathlib import Path
from unittest.mock import Mock, call

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
APPLY_PY = REPO_ROOT / "opentofu" / "cfgmgt" / "apply.py"
CHART_DIR = REPO_ROOT / "helm"


def _load_apply():
    """Import apply.py as a module without executing its CLI entry point."""
    spec = importlib.util.spec_from_file_location("cfgmgt_apply", APPLY_PY)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load spec for {APPLY_PY}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_helm_registers_dependency_repository_before_locked_build(monkeypatch, tmp_path):
    """A fresh Helm config needs the repository registered before it can use Chart.lock."""
    # apply.py sets KUBECONFIG on import. Track it so pytest restores the prior environment.
    with monkeypatch.context() as env:
        env.setenv("KUBECONFIG", str(tmp_path / "kubeconfig"))
        apply = _load_apply()

    repo = "https://charts.example.test"
    dependency_list = f"NAME    VERSION   REPOSITORY   STATUS\nexample ~1.0.0    {repo} missing"
    run_cmd = Mock(side_effect=[(dependency_list, "", 0), ("", "", 0), ("", "", 0)])
    monkeypatch.setattr(apply, "run_cmd", run_cmd)

    chart_path = str(CHART_DIR)
    assert apply.helm_resolve_dependencies(chart_path)
    assert run_cmd.call_args_list == [
        call(["helm", "dependency", "list", chart_path]),
        call(["helm", "repo", "add", "--force-update", "example", repo]),
        call(["helm", "dependency", "build", chart_path]),
    ]
