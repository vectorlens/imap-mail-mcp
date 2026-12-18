#!/bin/sh
# Build droplet (from digitalocean/droplet-1-clicks): the application tag DigitalOcean reads from the image.
: "${application_name:?}" "${application_version:?}"
mkdir -p /var/lib/digitalocean
cat >> /var/lib/digitalocean/application.info <<EOM
application_name="${application_name}"
build_date="$(date +%Y-%m-%d)"
distro="$(lsb_release -s -i)"
distro_release="$(lsb_release -s -r)"
distro_codename="$(lsb_release -s -c)"
distro_arch="$(uname -m)"
application_version="${application_version}"
EOM
