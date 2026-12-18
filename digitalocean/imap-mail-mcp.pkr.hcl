# DigitalOcean Marketplace image (Droplet 1-Click) of IMAP Mail MCP in remote mode: a company runs the connector on its
# own droplet for its own mailboxes at its mail provider.
#
#   cd digitalocean
#   packer init imap-mail-mcp.pkr.hcl
#   DIGITALOCEAN_API_TOKEN=... packer build -var connector_version=0.2.0 imap-mail-mcp.pkr.hcl
#
# Follows digitalocean/marketplace-partners (scripts/90-cleanup.sh and scripts/99-img-check.sh are its files,
# unchanged, from commit fb9f872) and the layout of digitalocean/droplet-1-clicks: files/ is copied onto the build
# droplet, scripts/ run in order, cleanup and the image check run last. tests/lima.sh runs the same steps in a local
# Ubuntu 24.04 VM without DigitalOcean.

packer {
  required_version = "= 1.16.3"
  required_plugins {
    digitalocean = {
      version = "= 1.4.2"
      source  = "github.com/digitalocean/digitalocean"
    }
  }
}

variable "do_token" {
  type      = string
  default   = env("DIGITALOCEAN_API_TOKEN")
  sensitive = true
}

variable "connector_version" {
  type        = string
  description = "Tag of ghcr.io/vectorlens/imap-mail-mcp baked into the image (a release, e.g. 0.2.0)."
}

variable "region" {
  type    = string
  default = "nyc3"
}

# The $6 droplet, as DigitalOcean asks: an image built on the smallest disk runs on every size.
variable "size" {
  type    = string
  default = "s-1vcpu-1gb"
}

locals {
  image_name = "imap-mail-mcp-${var.connector_version}-24-04-${formatdate("YYYYMMDDhhmm", timestamp())}"
  provision_env = [
    "DEBIAN_FRONTEND=noninteractive",
    "LC_ALL=C",
    "LANG=en_US.UTF-8",
    "LC_CTYPE=en_US.UTF-8",
    "application_name=IMAP Mail MCP",
    "application_version=${var.connector_version}",
    "connector_version=${var.connector_version}",
    "pull_connector=1",
  ]
}

source "digitalocean" "imap_mail_mcp" {
  api_token     = var.do_token
  image         = "ubuntu-24-04-x64"
  region        = var.region
  size          = var.size
  ssh_username  = "root"
  snapshot_name = local.image_name
}

build {
  sources = ["source.digitalocean.imap_mail_mcp"]

  provisioner "shell" {
    inline = ["cloud-init status --wait"]
  }

  provisioner "file" {
    source      = "files/etc/"
    destination = "/etc/"
  }

  provisioner "file" {
    source      = "files/opt/"
    destination = "/opt/"
  }

  provisioner "file" {
    source      = "files/var/"
    destination = "/var/"
  }

  provisioner "shell" {
    environment_vars = local.provision_env
    scripts = [
      "scripts/05-packages.sh",
      "scripts/10-imap-mail-mcp.sh",
      "scripts/18-force-ssh-logout.sh",
      "scripts/20-application-tag.sh",
      "scripts/90-cleanup.sh",
      "scripts/99-img-check.sh",
    ]
  }
}
