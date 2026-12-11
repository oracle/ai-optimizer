# Copyright (c) 2024, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
# spell-checker: disable

// Loadbalancer
resource "oci_load_balancer_backend_set" "client_lb_backend_set" {
  load_balancer_id = var.lb_id
  name             = format("%s-client-lbbs", var.label_prefix)
  policy           = "LEAST_CONNECTIONS"
  health_checker {
    port                = local.streamlit_client_port
    protocol            = "HTTP"
    is_force_plain_text = false
    url_path            = "/_stcore/health"
  }
  ssl_configuration {
    verify_peer_certificate = false
  }
}

resource "oci_load_balancer_backend_set" "server_lb_backend_set" {
  load_balancer_id = var.lb_id
  name             = format("%s-server-lbbs", var.label_prefix)
  policy           = "LEAST_CONNECTIONS"
  health_checker {
    port                = local.fastapi_server_port
    protocol            = "HTTP"
    is_force_plain_text = false
    url_path            = "/v1/liveness"
  }
  ssl_configuration {
    verify_peer_certificate = false
  }
}

resource "oci_load_balancer_rule_set" "client_headers" {
  load_balancer_id = var.lb_id
  name             = format("%s_client_headers", var.label_prefix)

  items {
    action                       = "HTTP_HEADER"
    http_large_header_size_in_kb = 16
  }
}

resource "oci_load_balancer_listener" "client_https_lb_listener" {
  load_balancer_id         = var.lb_id
  name                     = format("%s-client-https-lb-listener", var.label_prefix)
  default_backend_set_name = oci_load_balancer_backend_set.client_lb_backend_set.name
  port                     = var.lb_client_https_port
  protocol                 = "HTTP"
  rule_set_names           = [oci_load_balancer_rule_set.client_headers.name]
  ssl_configuration {
    certificate_ids         = [var.lb_certificate_ocid]
    verify_peer_certificate = false
    protocols               = ["TLSv1.2", "TLSv1.3"]
  }
  connection_configuration {
    idle_timeout_in_seconds = local.lb_idle_timeout_in_seconds
  }
}

resource "oci_load_balancer_listener" "server_https_lb_listener" {
  load_balancer_id         = var.lb_id
  name                     = format("%s-server-https-lb-listener", var.label_prefix)
  default_backend_set_name = oci_load_balancer_backend_set.server_lb_backend_set.name
  port                     = var.lb_server_https_port
  protocol                 = "HTTP"
  ssl_configuration {
    certificate_ids         = [var.lb_certificate_ocid]
    verify_peer_certificate = false
    protocols               = ["TLSv1.2", "TLSv1.3"]
  }
  connection_configuration {
    idle_timeout_in_seconds = local.lb_idle_timeout_in_seconds
  }
}

resource "oci_load_balancer_backend" "client_lb_backend" {
  load_balancer_id = var.lb_id
  backendset_name  = oci_load_balancer_backend_set.client_lb_backend_set.name
  ip_address       = oci_core_instance.instance.private_ip
  port             = local.streamlit_client_port
}

resource "oci_load_balancer_backend" "server_lb_backend" {
  load_balancer_id = var.lb_id
  backendset_name  = oci_load_balancer_backend_set.server_lb_backend_set.name
  ip_address       = oci_core_instance.instance.private_ip
  port             = local.fastapi_server_port
}

// Compute Instance
resource "oci_core_instance" "instance" {
  compartment_id      = var.compartment_id
  display_name        = format("%s-compute", var.label_prefix)
  availability_domain = var.availability_domains[0]
  shape               = local.vm_compute_shape
  dynamic "shape_config" {
    for_each = var.vm_is_gpu_shape ? [] : [1]
    content {
      memory_in_gbs = var.compute_cpu_memory_gbs
      ocpus         = var.compute_cpu_ocpu
    }
  }
  source_details {
    source_type             = "image"
    source_id               = data.oci_core_images.images.images[0].id
    boot_volume_size_in_gbs = 100
  }
  instance_options {
    are_legacy_imds_endpoints_disabled = true
  }
  agent_config {
    are_all_plugins_disabled = false
    is_management_disabled   = false
    is_monitoring_disabled   = false
    plugins_config {
      desired_state = "ENABLED"
      name          = "Bastion"
    }
  }
  create_vnic_details {
    subnet_id        = var.private_subnet_id
    assign_public_ip = false
    nsg_ids          = [oci_core_network_security_group.compute.id]
  }
  metadata = {
    user_data = data.cloudinit_config.workers.rendered
  }
  lifecycle {
    create_before_destroy = true
    ignore_changes        = [source_details.0.source_id, defined_tags]
  }
}
