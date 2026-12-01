locals {
  compartment_id = var.compartment_ocid != "" ? var.compartment_ocid : var.tenancy_ocid
  domain_name    = "${var.duckdns_domain}.duckdns.org"
  repo_path      = replace(replace(var.git_repo_url, "https://github.com/", ""), ".git", "")
  root_app_url   = "https://raw.githubusercontent.com/${local.repo_path}/${var.git_branch}/clusters/prod/root-app.yaml"
}

data "oci_identity_availability_domains" "available" {
  compartment_id = local.compartment_id
}

data "oci_core_images" "ubuntu_arm" {
  compartment_id           = local.compartment_id
  operating_system         = "Canonical Ubuntu"
  operating_system_version = "24.04"
  shape                    = "VM.Standard.A1.Flex"
  state                    = "AVAILABLE"
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

resource "oci_core_vcn" "campus" {
  compartment_id = local.compartment_id
  cidr_block     = "10.20.0.0/16"
  display_name   = "ntnu-campus-vcn"
  dns_label      = "ntnucampus"
}

resource "oci_core_internet_gateway" "campus" {
  compartment_id = local.compartment_id
  vcn_id         = oci_core_vcn.campus.id
  display_name   = "ntnu-campus-internet-gateway"
  enabled        = true
}

resource "oci_core_route_table" "public" {
  compartment_id = local.compartment_id
  vcn_id         = oci_core_vcn.campus.id
  display_name   = "ntnu-campus-public-routes"

  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.campus.id
  }
}

resource "oci_core_security_list" "public" {
  compartment_id = local.compartment_id
  vcn_id         = oci_core_vcn.campus.id
  display_name   = "ntnu-campus-public-rules"

  ingress_security_rules {
    protocol = "6"
    source   = var.ssh_allowed_cidr

    tcp_options {
      min = 22
      max = 22
    }
  }

  # 80/443 are the public game and API. 9443 is the Beszel monitor, 9444 is
  # the Argo CD UI, and 9445 is the T3 tactical board. k3s ServiceLB binds these
  # ports on the single node.
  dynamic "ingress_security_rules" {
    for_each = toset(["80", "443", "9443", "9444", "9445"])
    content {
      protocol = "6"
      source   = "0.0.0.0/0"

      tcp_options {
        min = tonumber(ingress_security_rules.value)
        max = tonumber(ingress_security_rules.value)
      }
    }
  }

  egress_security_rules {
    protocol    = "all"
    destination = "0.0.0.0/0"
  }
}

resource "oci_core_subnet" "public" {
  compartment_id             = local.compartment_id
  vcn_id                     = oci_core_vcn.campus.id
  cidr_block                 = "10.20.1.0/24"
  display_name               = "ntnu-campus-public-subnet"
  dns_label                  = "campus"
  route_table_id             = oci_core_route_table.public.id
  security_list_ids          = [oci_core_security_list.public.id]
  prohibit_public_ip_on_vnic = false
}

resource "oci_core_instance" "campus" {
  compartment_id      = local.compartment_id
  availability_domain = data.oci_identity_availability_domains.available.availability_domains[0].name
  display_name        = "ntnu-campus-game"
  shape               = "VM.Standard.A1.Flex"

  shape_config {
    ocpus         = 2
    memory_in_gbs = 12
  }

  source_details {
    source_type             = "image"
    source_id               = data.oci_core_images.ubuntu_arm.images[0].id
    boot_volume_size_in_gbs = 50
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.public.id
    assign_public_ip = true
    hostname_label   = "ntnucampus"
  }

  metadata = {
    ssh_authorized_keys = trimspace(var.ssh_public_key)
    user_data = base64encode(templatefile("${path.module}/cloud-init.yaml.tftpl", {
      domain_name    = local.domain_name
      k3s_version    = var.k3s_version
      argocd_version = var.argocd_version
      root_app_url   = local.root_app_url
      repo_path      = local.repo_path
      git_branch     = var.git_branch
    }))
  }

  lifecycle {
    prevent_destroy = true

    # The instance predates k3s. A cloud-init change would replace it, which
    # prevent_destroy correctly blocks. Keep metadata out of the diff so the
    # existing VM can be migrated in place by scripts/bootstrap-vm.sh. New
    # instances created from this configuration still receive the k3s
    # cloud-init below.
    ignore_changes = [source_details, metadata]
  }
}

# Persistent block volume for the SQLite database.
#
# The database must outlive the instance and every redeploy. Keeping it on a
# separate volume means a new image, a container restart, or even instance
# replacement cannot destroy player accounts or world data.
resource "oci_core_volume" "data" {
  compartment_id      = local.compartment_id
  availability_domain = data.oci_identity_availability_domains.available.availability_domains[0].name
  display_name        = "ntnu-campus-data"
  size_in_gbs         = 50

  lifecycle {
    prevent_destroy = true
  }
}

resource "oci_core_volume_attachment" "data" {
  attachment_type = "paravirtualized"
  instance_id     = oci_core_instance.campus.id
  volume_id       = oci_core_volume.data.id
  device          = "/dev/oracleoci/oraclevdb"
}
