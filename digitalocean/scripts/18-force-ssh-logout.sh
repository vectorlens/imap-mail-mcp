#!/bin/sh
# Build droplet (from digitalocean/droplet-1-clicks): root logins wait until the first boot has finished;
# files/var/lib/cloud/scripts/per-instance/001_onboot removes this block again.
cat >> /etc/ssh/sshd_config <<EOM
Match User root
        ForceCommand echo "Please wait while we get your droplet ready..."
EOM
