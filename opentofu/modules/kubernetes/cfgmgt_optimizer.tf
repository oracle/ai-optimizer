# Copyright (c) 2024, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
# spell-checker: disable

locals {
  # BYO OCIR contract: every image must come from the BYO registry. The
  # SigNoz subchart's images honor `global.imageRegistry`, so byo_ocir_url
  # is forwarded as-is and the operator mirrors the upstream
  # `<owner>/<image>:<tag>` paths under it.
  optimizer_values = templatefile("${path.module}/templates/ai-optimizer-values.yaml", {
    label                    = var.label_prefix
    compartment_id           = var.compartment_id
    repository_base          = local.repository_base
    oci_region               = var.region
    db_type                  = var.db_conn.db_type
    db_ocid                  = var.db_ocid
    db_dsn                   = var.db_conn.service
    db_name                  = lower(var.db_name)
    install_ollama           = var.node_pool_gpu_deploy
    app_version              = var.app_version
    client_cookie_secret     = var.client_cookie_secret
    oidc_enabled             = var.oidc_issuer != ""
    oidc_issuer              = var.oidc_issuer
    oidc_discovery_url       = var.oidc_discovery_url
    oidc_audience            = var.oidc_audience
    oidc_required_scopes     = jsonencode(tolist(var.oidc_required_scopes))
    oidc_client_id           = var.oidc_client_id
    oidc_redirect_uri        = var.oidc_redirect_uri
    oidc_admin_subject       = var.oidc_admin_subject
    oidc_public_server_url   = var.oidc_public_server_url
    memory_oci_group         = lookup(var.memory_oci, "group", "")
    memory_oci_scope         = lookup(var.memory_oci, "scope", "")
    ssl_hostname             = var.ssl_hostname
    lb_certificate_ocid      = var.lb_certificate_ocid
    is_observability_enabled = var.is_observability_enabled
    ocir_url                 = var.byo_ocir_url
    object_storage_bucket    = var.object_storage_bucket
  })
}

resource "local_sensitive_file" "optimizer_values" {
  count           = var.deploy_optimizer ? 1 : 0
  content         = local.optimizer_values
  filename        = "${path.root}/cfgmgt/stage/ai-optimizer-values.yaml"
  file_permission = 0600
}
