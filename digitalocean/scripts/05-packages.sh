#!/bin/bash
# Build droplet: system updates and the packages the image needs, all from Ubuntu's own archive, so unattended
# security upgrades cover Docker too.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

packages=(
  ca-certificates curl docker.io docker-compose-v2 logrotate python3 sqlite3 tzdata ufw unattended-upgrades
)
dpkg_opts=(-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)

apt-get -qqy update
apt-get -qqy "${dpkg_opts[@]}" full-upgrade
apt-get -qqy "${dpkg_opts[@]}" install "${packages[@]}"
apt-get -qqy clean
