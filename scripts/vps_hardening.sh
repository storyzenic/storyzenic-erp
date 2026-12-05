#!/usr/bin/env bash
set -euo pipefail

# Hostinger KVM2 Hardening Script (Ubuntu 24.04 LTS, run as root)
DEPLOY_USER="${DEPLOY_USER:-deploy}"
SWAP_SIZE_GB="${SWAP_SIZE_GB:-4}"

apt-get update && apt-get upgrade -y
apt-get install -y ufw fail2ban curl ca-certificates gnupg age rclone

if ! id "$DEPLOY_USER" &>/dev/null; then
  adduser --disabled-password --gecos "" "$DEPLOY_USER"
  usermod -aG sudo "$DEPLOY_USER"
  echo "$DEPLOY_USER ALL=(ALL) NOPASSWD: /usr/bin/docker compose *, /usr/bin/systemctl reload caddy, /usr/bin/systemctl restart caddy" > "/etc/sudoers.d/90-$DEPLOY_USER"
  chmod 440 "/etc/sudoers.d/90-$DEPLOY_USER"
  mkdir -p "/home/$DEPLOY_USER/.ssh"
  if [ -s /root/.ssh/authorized_keys ]; then
    cp /root/.ssh/authorized_keys "/home/$DEPLOY_USER/.ssh/authorized_keys"
    chown -R "$DEPLOY_USER:$DEPLOY_USER" "/home/$DEPLOY_USER/.ssh"
    chmod 700 "/home/$DEPLOY_USER/.ssh"
    chmod 600 "/home/$DEPLOY_USER/.ssh/authorized_keys"
  fi
fi

# Configure 4GB swapfile if not already present (protects 8GB KVM2 from OOM during pg_dump/builds)
if ! swapon --show | grep -q '/swapfile'; then
  fallocate -l "${SWAP_SIZE_GB}G" /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  sysctl -w vm.swappiness=10
fi

# Guard: never disable SSH password auth unless deploy user has a non-empty authorized_keys file
if [ -s "/home/$DEPLOY_USER/.ssh/authorized_keys" ]; then
  mkdir -p /etc/ssh/sshd_config.d
  cat > /etc/ssh/sshd_config.d/99-storyzenic.conf <<'EOF'
PermitRootLogin no
PasswordAuthentication no
PubkeyAuthentication yes
X11Forwarding no
MaxAuthTries 4
EOF
  sshd -t && systemctl reload ssh || systemctl restart ssh
else
  echo "[hardening] WARN: /home/$DEPLOY_USER/.ssh/authorized_keys is empty; keeping SSH config unchanged to prevent lockout." >&2
fi

# Firewall: SSH, HTTP, HTTPS only (app:5000 stays internal on Docker bridge behind Caddy)
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

# Fail2ban for SSH
systemctl enable --now fail2ban

echo "[hardening] Complete. Install Docker from https://get.docker.com and add $DEPLOY_USER to docker group."
