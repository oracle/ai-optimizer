# Copyright (c) 2024, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
# spell-checker: disable

resource "oci_core_vcn" "vcn" {
  compartment_id = var.compartment_id
  cidr_blocks    = var.vcn_cidr[var.infra]
  display_name   = "${var.label_prefix}-vcn"
  dns_label      = var.label_prefix
  lifecycle {
    ignore_changes = [
      cidr_blocks,
    ]
  }
}

// Lock Down Default Sec List
resource "oci_core_default_security_list" "lockdown" {
  compartment_id             = oci_core_vcn.vcn.compartment_id
  display_name               = "${var.label_prefix}-default-sec-list"
  manage_default_resource_id = oci_core_vcn.vcn.default_security_list_id
  egress_security_rules {
    description      = "Egress for Bastion Access"
    destination      = "0.0.0.0/0"
    destination_type = "CIDR_BLOCK"
    protocol         = "all"
    stateless        = "false"
  }
}

// Public Subnet
resource "oci_core_internet_gateway" "igw" {
  compartment_id = oci_core_vcn.vcn.compartment_id
  vcn_id         = oci_core_vcn.vcn.id
  display_name   = "${var.label_prefix}-igw"
  enabled        = "true"
}

resource "oci_core_default_route_table" "public_route_table" {
  display_name = "${var.label_prefix}-public-route-table"
  route_rules {
    description       = "traffic to/from internet"
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.igw.id
  }
  manage_default_resource_id = oci_core_vcn.vcn.default_route_table_id
}

resource "oci_core_subnet" "public" {
  cidr_block                 = cidrsubnet(one(oci_core_vcn.vcn.cidr_blocks), 1, 1)
  compartment_id             = oci_core_vcn.vcn.compartment_id
  vcn_id                     = oci_core_vcn.vcn.id
  display_name               = "${var.label_prefix}-public"
  dns_label                  = oci_core_vcn.vcn.dns_label == null ? null : "publ"
  prohibit_public_ip_on_vnic = false
  route_table_id             = oci_core_default_route_table.public_route_table.id
  lifecycle {
    ignore_changes = [
      cidr_block,
    ]
  }
}

// Private Subnet
resource "oci_core_service_gateway" "sgw" {
  compartment_id = oci_core_vcn.vcn.compartment_id
  vcn_id         = oci_core_vcn.vcn.id
  display_name   = "${var.label_prefix}-sgw"
  services {
    service_id = var.oci_services.id
  }
}

resource "oci_core_nat_gateway" "ngw" {
  compartment_id = oci_core_vcn.vcn.compartment_id
  vcn_id         = oci_core_vcn.vcn.id
  display_name   = "${var.label_prefix}-ngw"
  block_traffic  = "false"
}

resource "oci_core_route_table" "private_route_table" {
  compartment_id = oci_core_vcn.vcn.compartment_id
  vcn_id         = oci_core_vcn.vcn.id
  display_name   = "${var.label_prefix}-private-route-table"
  route_rules {
    description       = "traffic to the internet"
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_nat_gateway.ngw.id
  }
  route_rules {
    description       = "traffic to OCI services"
    destination       = var.oci_services.cidr_block
    destination_type  = "SERVICE_CIDR_BLOCK"
    network_entity_id = oci_core_service_gateway.sgw.id
  }
  lifecycle {
    ignore_changes = all
  }
}

resource "oci_core_subnet" "private" {
  cidr_block                 = cidrsubnet(one(oci_core_vcn.vcn.cidr_blocks), 1, 0)
  compartment_id             = oci_core_vcn.vcn.compartment_id
  vcn_id                     = oci_core_vcn.vcn.id
  display_name               = "${var.label_prefix}-private"
  dns_label                  = oci_core_vcn.vcn.dns_label == null ? null : "priv"
  prohibit_public_ip_on_vnic = true
  route_table_id             = oci_core_route_table.private_route_table.id
  lifecycle {
    ignore_changes = [
      cidr_block,
    ]
  }
}
