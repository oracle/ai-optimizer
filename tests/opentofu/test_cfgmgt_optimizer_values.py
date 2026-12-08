"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Contract tests for opentofu/modules/kubernetes/templates/ai-optimizer-values.yaml:
under k8s_byo_ocir_url every chart-managed AND SigNoz subchart image must
resolve through global.imageRegistry (Helm propagates the parent
`global.*` namespace into subcharts), and the rendered chart must not
require external network downloads in BYO registry mode.
"""
# spell-checker: disable

import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
TEMPLATE_PATH = REPO_ROOT / "opentofu" / "modules" / "kubernetes" / "templates" / "ai-optimizer-values.yaml"
CHART_DIR = REPO_ROOT / "helm"
ROOT_MAIN_PATH = REPO_ROOT / "opentofu" / "main.tf"
ROOT_PROVIDER_PATH = REPO_ROOT / "opentofu" / "provider.tf"
ROOT_VARIABLES_PATH = REPO_ROOT / "opentofu" / "variables.tf"
ROOT_OIDC_PATH = REPO_ROOT / "opentofu" / "iam_oidc.tf"
ROOT_OUTPUT_PATH = REPO_ROOT / "opentofu" / "output.tf"
ROOT_SCHEMA_PATH = REPO_ROOT / "opentofu" / "schema.yaml"
K8S_VARIABLES_PATH = REPO_ROOT / "opentofu" / "modules" / "kubernetes" / "variables.tf"
K8S_MANIFEST_PATH = REPO_ROOT / "opentofu" / "modules" / "kubernetes" / "templates" / "k8s-manifest.yaml"
VM_VARIABLES_PATH = REPO_ROOT / "opentofu" / "modules" / "vm" / "variables.tf"
VM_COMPUTE_TEMPLATE_PATH = REPO_ROOT / "opentofu" / "modules" / "vm" / "templates" / "cloudinit-compute.tpl"
VM_DATABASE_TEMPLATE_PATH = REPO_ROOT / "opentofu" / "modules" / "vm" / "templates" / "cloudinit-database.tpl"
BYO_URL = "iad.ocir.io/byo-namespace"
COOKIE_SECRET = "cccccccccccccccccccccccccccccccc"

TOFU_BIN: str = shutil.which("tofu") or ""
HELM_BIN: str = shutil.which("helm") or ""
pytestmark = pytest.mark.skipif(not TOFU_BIN, reason="tofu binary not available")

# Compiled once: external-download detector splits a `wget`/`curl <url>` line
# into the scheme-stripped host and lets internal_host_re decide whether
# it's cluster-local. ${VAR} is treated as internal because in-cluster
# probes resolve those at runtime from Service env, never public DNS.
_FETCH_RE = re.compile(
    r"(?:^|[\s'\"`])(?:wget|curl)\b[^\n;&|]*?\bhttps?://([^\s'\"`>]+)",
    re.IGNORECASE,
)
_INTERNAL_HOST_RE = re.compile(
    r"^(?:127\.|localhost|signoz-|\$\{?\w+\}?|"
    r"[\w.-]+\.svc(?:\.cluster\.local)?)(?:[:/]|$)",
    re.IGNORECASE,
)


def _render(
    tmp_path: Path,
    is_obs: bool,
    byo_url: str,
    ssl_hostname: str = "optimizer.example.test",
    oidc_enabled: bool = True,
    memory_oci: bool = False,
) -> str:
    """Render ai-optimizer-values.yaml the way cfgmgt_optimizer.tf does:
    is_observability_enabled forwards directly; byo_ocir_url is
    forwarded as ocir_url."""
    is_obs_hcl = "true" if is_obs else "false"
    oidc_enabled_hcl = "true" if oidc_enabled else "false"
    memory_group = "AIO_test_Users" if memory_oci else ""
    memory_scope = "https://optimizer.example.test/agent-memory/connect" if memory_oci else ""
    main_tf = tmp_path / "main.tf"
    main_tf.write_text(
        textwrap.dedent(
            f'''
            locals {{
              is_observability_enabled = {is_obs_hcl}
              byo_ocir_url             = "{byo_url}"
              rendered = templatefile("{TEMPLATE_PATH}", {{
                label                    = "test"
                compartment_id           = "ocid1.compartment.oc1..test"
                repository_base          = local.byo_ocir_url == "" ? "iad.ocir.io/managed/test" : local.byo_ocir_url
                oci_region               = "us-ashburn-1"
                db_type                  = "ADB-S"
                db_ocid                  = "ocid1.test"
                db_dsn                   = "test"
                db_name                  = "test"
                node_pool_gpu_deploy     = false
                install_ollama           = false
                app_version              = "0.0.0"
                client_cookie_secret     = "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
                oidc_enabled             = {oidc_enabled_hcl}
                oidc_issuer              = "https://identity.example.test"
                oidc_discovery_url       = "https://domain.example.test/.well-known/openid-configuration"
                oidc_audience            = "optimizer-api"
                oidc_required_scopes     = jsonencode(["optimizer.read"])
                oidc_client_id           = "optimizer-client"
                oidc_redirect_uri        = "https://optimizer.example.test/oauth2callback"
                oidc_admin_subject       = "admin-subject"
                oidc_public_server_url   = "https://optimizer.example.test"
                memory_oci_group         = "{memory_group}"
                memory_oci_scope         = "{memory_scope}"
                ssl_hostname             = "{ssl_hostname}"
                lb_certificate_ocid      = "ocid1.certificate.oc1..test"
                is_observability_enabled = local.is_observability_enabled
                ocir_url                 = local.byo_ocir_url
                object_storage_bucket    = ""
              }})
            }}
            output "rendered" {{
              value = local.rendered
            }}
            '''
        ).strip()
    )
    subprocess.run(
        [TOFU_BIN, "init", "-no-color", "-backend=false"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [TOFU_BIN, "apply", "-no-color", "-auto-approve"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    out = subprocess.run(
        [TOFU_BIN, "output", "-no-color", "-raw", "rendered"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout


def _helm_template(values_path: Path) -> str:
    """helm template against the chart with the BYO values file."""
    return subprocess.run(
        [
            HELM_BIN,
            "template",
            "test",
            str(CHART_DIR),
            "-f",
            str(values_path),
            "--set",
            f"client.cookieSecret={COOKIE_SECRET}",
            "--set",
            "server.database.adb.skipCrdCheck=true",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_byo_database_paths_validate_complete_core_connection():
    """Root BYO inputs fail before rendering an empty CORE connection."""
    main = ROOT_MAIN_PATH.read_text()

    assert 'var.byo_db_type != "ADB-S"' in main
    assert "trimspace(var.byo_adb_ocid)" in main
    assert 'var.byo_db_type != "OTHER"' in main
    for variable in ("byo_odb_host", "byo_odb_service", "byo_db_password"):
        assert f"trimspace(var.{variable})" in main


def test_byo_type_variable_validation_supports_opentofu_1_5():
    provider = ROOT_PROVIDER_PATH.read_text()
    variables = ROOT_VARIABLES_PATH.read_text()
    start = variables.index('variable "byo_db_type"')
    end = variables.index('variable "byo_db_password"', start)
    referenced_variables = set(re.findall(r"\bvar\.(\w+)", variables[start:end]))

    assert 'required_version = ">= 1.5"' in provider
    assert referenced_variables == {"byo_db_type"}
    assert "var.byo_odb_port >= 1 && var.byo_odb_port <= 65535" in variables


def test_root_iac_provisions_and_forwards_oci_iam_oidc():
    oidc = ROOT_OIDC_PATH.read_text()
    variables = ROOT_VARIABLES_PATH.read_text()
    data = (REPO_ROOT / "opentofu" / "data.tf").read_text()
    kubernetes = (REPO_ROOT / "opentofu" / "module_kubernetes.tf").read_text()
    vm = (REPO_ROOT / "opentofu" / "module_vm.tf").read_text()

    assert 'resource "oci_identity_domains_app" "optimizer"' in oidc
    assert 'resource "oci_identity_domains_grant" "optimizer_admin"' in oidc
    assert "name           = local.optimizer_identity_domain_name" in data
    assert 'type           = local.optimizer_identity_domain_name == null ? "DEFAULT" : null' in data
    assert 'reverse(split("/", local.optimizer_oci_username))' in oidc
    assert 'grant_mechanism = "ADMINISTRATOR_TO_USER"' in oidc
    group, group_grant = oidc.split('resource "oci_identity_domains_group" "optimizer_users"', 1)[1].split(
        'resource "oci_identity_domains_grant" "optimizer_users"', 1
    )
    assert "local.uses_oci_oidc ? 1 : 0" in group
    assert "value = local.optimizer_admin_user.id" in group
    assert "ignore_changes = [members]" in group
    assert "local.uses_oci_oidc ? 1 : 0" in group_grant
    assert 'grant_mechanism = "ADMINISTRATOR_TO_GROUP"' in group_grant
    assert "value = oci_identity_domains_group.optimizer_users[0].id" in group_grant
    assert "value = oci_identity_domains_app.optimizer[0].id" in group_grant
    assert "allow_access_control      = true" in oidc
    assert "is_oauth_client           = true" in oidc
    assert "is_oauth_resource         = true" in oidc
    assert "sensitive(oci_identity_domains_app.optimizer[0].client_secret)" in oidc
    assert 'default     = "oci_oidc"' in variables
    assert "local.uses_oci_oidc ? 1 : 0" in oidc

    for name in (
        "oidc_issuer",
        "oidc_discovery_url",
        "oidc_audience",
        "oidc_required_scopes",
        "oidc_client_id",
        "oidc_client_secret",
        "oidc_redirect_uri",
        "oidc_admin_subject",
        "oidc_public_server_url",
    ):
        assert f"{name}" in kubernetes
        assert f"local.{name}" in kubernetes
        assert f"{name}" in vm
        assert f"local.{name}" in vm


def test_root_iac_supports_external_oidc_and_local_database_authentication():
    oidc = ROOT_OIDC_PATH.read_text()
    variables = ROOT_VARIABLES_PATH.read_text()
    data = (REPO_ROOT / "opentofu" / "data.tf").read_text()

    assert 'contains(["oci_oidc", "external_oidc", "local_database"]' in variables
    for name in (
        "external_oidc_issuer",
        "external_oidc_discovery_url",
        "external_oidc_audience",
        "external_oidc_required_scopes",
        "external_oidc_admin_subject",
        "external_oidc_client_id",
        "external_oidc_client_secret",
    ):
        assert f'variable "{name}"' in variables
    assert "sensitive   = true" in variables
    assert "local.uses_external_oidc ? trimspace(var.external_oidc_issuer)" in oidc
    assert "local.uses_external_oidc ? toset([for scope in var.external_oidc_required_scopes" in oidc
    assert "local.uses_external_oidc ? var.external_oidc_client_secret" in oidc
    assert "count    = local.uses_oci_oidc ? 1 : 0" in data
    assert "external_oidc_issuer is required" in oidc


def test_resource_manager_defaults_to_oci_oidc_and_reveals_external_fields():
    schema = yaml.safe_load(ROOT_SCHEMA_PATH.read_text())
    variables = schema["variables"]

    assert variables["optimizer_authentication"]["default"] == "oci_oidc"
    assert variables["optimizer_authentication"]["enum"] == ["oci_oidc", "external_oidc", "local_database"]
    for name in (
        "external_oidc_issuer",
        "external_oidc_discovery_url",
        "external_oidc_audience",
        "external_oidc_required_scopes",
        "external_oidc_admin_subject",
        "external_oidc_client_id",
        "external_oidc_client_secret",
    ):
        assert variables[name]["visible"] == {"eq": ["optimizer_authentication", "external_oidc"]}


def test_local_database_login_output_is_sensitive():
    outputs = ROOT_OUTPUT_PATH.read_text()
    schema = yaml.safe_load(ROOT_SCHEMA_PATH.read_text())

    start = outputs.index('output "optimizer_database_login"')
    end = outputs.index("\n}\n", start)
    output = outputs[start:end]
    assert 'var.optimizer_authentication == "local_database"' in output
    assert 'username = "AI_OPTIMIZER"' in output
    assert "password = local.db_conn.password" in output
    assert "url" not in output
    assert "sensitive = true" in output
    assert schema["outputs"]["optimizer_database_login"]["type"] == "map"
    assert schema["outputs"]["optimizer_database_login"]["sensitive"] is True


def test_database_authentication_omits_packaged_oidc_settings():
    manifest = K8S_MANIFEST_PATH.read_text()
    vm_cloud_init = VM_COMPUTE_TEMPLATE_PATH.read_text()

    assert "%{ if deploy_optimizer && oidc_enabled ~}" in manifest
    assert '%{~ if oidc_issuer != "" }' in vm_cloud_init
    assert manifest.index("%{ if deploy_optimizer && oidc_enabled ~}") < manifest.index(
        "name: ai-optimizer-oidc-${label}"
    )
    assert vm_cloud_init.index('%{~ if oidc_issuer != "" }') < vm_cloud_init.index("AIO_OIDC_ISSUER=")


def test_local_database_values_omit_oidc_configuration(tmp_path):
    rendered = _render(tmp_path, is_obs=False, byo_url="", oidc_enabled=False)

    assert "authentication:" not in rendered
    assert "ai-optimizer-oidc" not in rendered
    assert "clientId:" not in rendered


def test_oke_workloads_use_service_account_scoped_identity(tmp_path):
    rendered = yaml.safe_load(_render(tmp_path, is_obs=False, byo_url=""))
    assert rendered["server"]["serviceAccount"] == {
        "create": True,
        "name": "test-server",
        "automountServiceAccountToken": True,
    }

    policy = (REPO_ROOT / "opentofu" / "modules" / "kubernetes" / "iam.tf").read_text()
    assert "request.principal.service_account = '%s-server'" in policy
    assert "request.principal.service_account = '%s-buildkit'" in policy
    assert 'var.deploy_optimizer && var.byo_ocir_url == ""' in policy
    assert "request.principal.cluster_id = '%s'" in policy
    assert "target.bucket.name = '%s'" in policy
    assert "use generative-ai-family in tenancy" not in policy
    assert "manage objects in compartment" not in policy

    manifest = K8S_MANIFEST_PATH.read_text()
    assert "name: ${label}-buildkit" in manifest
    assert "serviceAccountName: ${label}-buildkit" in manifest

    vm_policy = (REPO_ROOT / "opentofu" / "modules" / "vm" / "iam.tf").read_text()
    assert "use autonomous-database-family" in vm_policy
    assert "where target.id = '%s'" in vm_policy
    assert "use generative-ai-family in tenancy" not in vm_policy
    assert "where target.bucket.name = '%s'" in vm_policy


@pytest.mark.parametrize("path", [K8S_VARIABLES_PATH, VM_VARIABLES_PATH])
def test_deployment_modules_reject_incomplete_db_conn(path: Path):
    """Both deployment modules validate the final generated connection."""
    variables = path.read_text()

    for field in ("username", "password", "service"):
        assert f"trimspace(var.db_conn.{field})" in variables
    assert "db_conn must provide a non-empty username, password, and service" in variables


def test_vm_installs_app_then_prepares_database_before_binding_authentication():
    vm_module = VM_COMPUTE_TEMPLATE_PATH.parent.parent
    parts = (vm_module / "data.tf").read_text()
    assert parts.index("50-custom-compute-init.sh") < parts.index("51-custom-database-init.sh")
    assert parts.index("51-custom-database-init.sh") < parts.index("52-custom-compute-start.sh")

    install = VM_COMPUTE_TEMPLATE_PATH.read_text().split("\nruncmd:", 1)[1]
    database_scripts, database = VM_DATABASE_TEMPLATE_PATH.read_text().split("\nruncmd:", 1)
    start = (vm_module / "templates" / "cloudinit-compute-start.tpl").read_text()
    assert "/tmp/app_setup.sh" in install
    assert "server.app.auth.setup" not in install
    assert "systemctl start" not in install
    wallet_and_schema = "su - oracleai -c '/tmp/db_setup.sh && /tmp/db_priv_sql.sh' || exit 1"
    assert "oci db autonomous-database generate-wallet --autonomous-database-id ${db_ocid}" in database_scripts
    assert "oci db autonomous-database get" not in database_scripts
    assert database.index(wallet_and_schema) < database.index("/run/aio-memory-db-setup.sh")
    assert "--memory-database-only" in database_scripts
    assert start.index("-m server.app.auth.setup") < start.index("systemctl start ai-optimizer.service")


def test_vm_database_provisioning_grants_local_member_administration():
    template = VM_DATABASE_TEMPLATE_PATH.read_text()

    for privilege in ("CREATE END USER", "ALTER END USER", "DROP END USER"):
        assert f'GRANT {privilege} TO "$AIO_DB_USERNAME"' in template


@pytest.fixture(scope="module")
def byo_helm_render(tmp_path_factory) -> tuple[str, str]:
    """Render the BYO values once per module and run helm template once.
    The three end-to-end BYO tests assert different invariants on the
    same output, so sharing the render avoids 3× tofu/helm work."""
    if not HELM_BIN:
        pytest.skip("helm binary not available")
    tmp_path = tmp_path_factory.mktemp("byo_helm_render")
    rendered = _render(tmp_path, is_obs=True, byo_url=BYO_URL)
    values_file = tmp_path / "values.yaml"
    values_file.write_text(rendered)
    return rendered, _helm_template(values_file)


def test_ocir_url_set_when_byo_ocir_set(tmp_path):
    """BYO sets the chart-wide global.imageRegistry; Helm propagates this
    into the SigNoz subchart's global block, so every subchart image
    resolves through the BYO registry alongside the chart's own images."""
    rendered = _render(tmp_path, is_obs=True, byo_url=BYO_URL)
    # Extract the top-level `global:` block (its child lines are indented;
    # the block ends at the first non-indented line).
    block_match = re.search(r"^global:\n((?:[ \t][^\n]*\n)+)", rendered, re.MULTILINE)
    assert block_match, "no top-level `global:` block found:\n" + rendered
    global_block = block_match.group(1)
    assert f'imageRegistry: "{BYO_URL}"' in global_block, (
        "global.imageRegistry must be set to byo_ocir_url so every image "
        "(chart-managed and SigNoz subchart) resolves under the BYO "
        "registry. Rendered:\n" + rendered
    )


def test_ocir_url_omitted_when_no_byo(tmp_path):
    """Without BYO the key must be absent (an empty string would force
    `/<owner>/<image>` paths instead of using upstream defaults)."""
    rendered = _render(tmp_path, is_obs=True, byo_url="")
    assert "signoz:\n  enabled: true" in rendered, (
        "signoz.enabled should be true when observability is on and no BYO OCIR is configured. Rendered:\n" + rendered
    )
    # Strip comment lines so an explanatory comment that mentions
    # imageRegistry doesn't accidentally pass for a real value.
    payload = "\n".join(line for line in rendered.splitlines() if not line.lstrip().startswith("#"))
    assert "imageRegistry" not in payload, (
        "global.imageRegistry must be omitted when byo_ocir_url is empty so "
        "the chart's per-image registry defaults apply. Rendered:\n" + rendered
    )


def test_signoz_block_omitted_when_observability_off(tmp_path):
    """When observability is off the entire signoz: block is omitted from
    the values file. The umbrella chart's default (signoz.enabled=false)
    then applies, leaving the subchart disabled."""
    rendered = _render(tmp_path, is_obs=False, byo_url="")
    payload = "\n".join(line for line in rendered.splitlines() if not line.lstrip().startswith("#"))
    assert re.search(r"^signoz:", payload, re.MULTILINE) is None, (
        "signoz: block should be absent when observability is off so the "
        "chart-default (enabled: false) governs. Rendered:\n" + rendered
    )


def test_otel_enabled_when_byo_ocir_set(tmp_path):
    """server.otel.enabled tracks is_observability_enabled."""
    rendered = _render(tmp_path, is_obs=True, byo_url=BYO_URL)
    # Pin to the server.otel block specifically — `enabled:` appears in
    # many places in the rendered values.
    assert re.search(r"^\s+otel:\n\s+enabled:\s+true\b", rendered, re.MULTILINE), (
        "server.otel.enabled must be true when observability is on. Rendered:\n" + rendered
    )


def test_render_uses_current_chart_value_names_and_pinned_tags(tmp_path):
    """The generated values must match the chart schema after the Helm
    best-practice key cleanup."""
    rendered = _render(tmp_path, is_obs=True, byo_url=BYO_URL)
    assert "ociConfig:" in rendered
    assert "authn:" in rendered
    assert "privAuthn:" in rendered
    assert "oci_config:" not in rendered
    assert "authN:" not in rendered
    assert "privAuthN:" not in rendered
    assert 'tag: "latest"' not in rendered
    assert rendered.count('tag: "0.0.0"') == 2
    assert rendered.count('oci-native-ingress.oraclecloud.com/backend-tls-enabled: "false"') == 2
    assert rendered.count("oci-native-ingress.oraclecloud.com/healthcheck-protocol: HTTP") == 2


def test_self_signed_render_uses_managed_certificate_without_hostname(tmp_path):
    rendered = _render(
        tmp_path,
        is_obs=False,
        byo_url="",
        ssl_hostname="",
    )
    assert rendered.count("oci-native-ingress.oraclecloud.com/certificate-ocid:") == 2
    assert 'host: ""' not in rendered
    assert '- ""' not in rendered


def test_generated_oke_values_reference_separate_memory_secrets(tmp_path):
    rendered = _render(tmp_path, is_obs=False, byo_url="", memory_oci=True)
    assert yaml.safe_load(rendered)["server"]["agentMemory"]["oci"] == {
        "group": "AIO_test_Users",
        "databaseScope": "https://optimizer.example.test/agent-memory/connect",
        "runtimeSecret": "ai-optimizer-memory-runtime-test",
        "databaseSecret": "ai-optimizer-memory-setup-test",
    }


def test_byo_render_passes_helm_validation(byo_helm_render):
    """A BYO render must pass helm template — catches the otel/signoz
    coupling regression where the chart validator rejects otel-on with
    no endpoint configured."""
    _, helm_stdout = byo_helm_render
    # If we got here, helm template succeeded (fixture used check=True).
    # The signoz collector services prove the otel endpoint is reachable.
    assert "kind: Service" in helm_stdout and "otel-collector" in helm_stdout


def test_byo_render_routes_signoz_images_through_registry(byo_helm_render):
    """Every signoz subchart image must resolve under the BYO registry."""
    _, helm_stdout = byo_helm_render
    image_lines = [line.strip() for line in helm_stdout.splitlines() if re.match(r"^\s*image:\s*['\"]?\S", line)]
    assert image_lines, "helm template produced no image lines: " + helm_stdout[:600]
    # The sqlcl image used by the database init job is intentionally pulled
    # from the Oracle Container Registry and is outside the BYO surface.
    out_of_scope = ("container-registry.oracle.com/database/sqlcl",)
    offenders = [
        line
        for line in image_lines
        if not any(skip in line for skip in out_of_scope)
        and ("docker.io" in line or (BYO_URL not in line and "localhost/" not in line))
    ]
    assert not offenders, "Some images are not routed through the BYO registry:\n  " + "\n  ".join(offenders)


def test_byo_render_makes_no_outbound_internet_calls(byo_helm_render):
    """Private-registry contract: no `wget`/`curl` to public hosts in
    container commands. The clickhouse `udf` initContainer downloads
    histogram-quantile from github.com at pod start; the BYO branch must
    keep it disabled.
    Comment lines (XML <!--, YAML #, // ) are skipped because rendered
    ConfigMap data legitimately contains inert source-doc URLs (e.g.
    github.com/pocoproject/poco)."""
    _, helm_stdout = byo_helm_render
    offenders: list[str] = []
    for i, line in enumerate(helm_stdout.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith(("<!--", "#", "//")):
            continue
        if any(not _INTERNAL_HOST_RE.match(host) for host in _FETCH_RE.findall(line)):
            offenders.append(f"line {i}: {stripped}")
    assert not offenders, (
        "BYO render still includes external runtime downloads. Disable or "
        "override the responsible subchart values:\n  " + "\n  ".join(offenders[:10])
    )
    assert "histogram-quantile" not in helm_stdout, (
        "clickhouse.initContainers.udf is still rendering under BYO; the "
        "optimizer template should set signoz.clickhouse.initContainers.udf"
        ".enabled=false so the install does not depend on runtime downloads."
    )
