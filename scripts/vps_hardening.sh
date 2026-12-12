#!/usr/bin/env bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

# Hostinger KVM2 Hardening Script (Ubuntu 24.04 LTS, run as root)
# NOTE: the deploy user is still powerful (it can deploy containers as root via the wrapper below).
# Treat its SSH key like a root key.
DEPLOY_USER="${DEPLOY_USER:-deploy}"
SWAP_SIZE_GB="${SWAP_SIZE_GB:-4}"
APP_DIR="${APP_DIR:-/opt/storyzenic-erp}"

apt-get update && apt-get -o Dpkg::Options::=--force-confold upgrade -y
apt-get install -y ufw fail2ban curl ca-certificates gnupg age rclone unattended-upgrades chrony

if ! id "$DEPLOY_USER" &>/dev/null; then
  adduser --disabled-password --gecos "" "$DEPLOY_USER"
  mkdir -p "/home/$DEPLOY_USER/.ssh"
  if [ -s /root/.ssh/authorized_keys ]; then
    cp /root/.ssh/authorized_keys "/home/$DEPLOY_USER/.ssh/authorized_keys"
    chown -R "$DEPLOY_USER:$DEPLOY_USER" "/home/$DEPLOY_USER/.ssh"
    chmod 700 "/home/$DEPLOY_USER/.ssh"
    chmod 600 "/home/$DEPLOY_USER/.ssh/authorized_keys"
  fi
fi

# Deployments go through a fixed-argument, root-owned wrapper instead of a wildcard `docker compose *` sudo rule
# (which is root-equivalent). The deploy user is NOT added to the docker group.
# Ownership model: $APP_DIR is a root-owned checkout (the deploy user cannot write to it), so `sudo sz-deploy` never runs
# files the deploy user could edit. The wrapper fetches/checks out the requested ref itself, derives RELEASE from the
# checked-out commit (so every deploy gets its own image tag and rollback has a previous tag) and then starts the stack.
cat > /usr/local/sbin/sz-deploy <<WRAP
#!/usr/bin/env bash
set -euo pipefail
APP_DIR="$APP_DIR"
REF="\${1:-}"
cd "\$APP_DIR"
_sz_deploy_refuse() {
  echo "[sz-deploy] ERROR: \$APP_DIR must be owned by root and not be group or world writable; docker-compose.prod.yml and Dockerfile must be owned by uid 0 and not group or world writable." >&2
  exit 1
}
if [ "\$(stat -c '%u' "\$APP_DIR")" != "0" ] || [ -n "\$(find "\$APP_DIR" -maxdepth 0 -perm /022 -print -quit)" ]; then
  _sz_deploy_refuse
fi
for _sz_f in docker-compose.prod.yml Dockerfile; do
  _sz_path="\$APP_DIR/\$_sz_f"
  if [ ! -f "\$_sz_path" ] || [ "\$(stat -c '%u' "\$_sz_path")" != "0" ] || [ -n "\$(find "\$_sz_path" -maxdepth 0 -perm /022 -print -quit)" ]; then
    _sz_deploy_refuse
  fi
done
if [ -n "\$REF" ]; then
  if ! [[ "\$REF" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}\$ ]]; then
    echo "[sz-deploy] ERROR: invalid git ref." >&2
    exit 1
  fi
  /usr/bin/git fetch --tags --prune origin
  # A previous deploy left HEAD detached, so fetch does not move refs/heads/<branch>. Resolve a branch
  # name to the remote-tracking ref that fetch just updated. Tags and origin/<branch> stay as given.
  TARGET="\$REF"
  if /usr/bin/git show-ref --verify --quiet "refs/remotes/origin/\${REF}"; then
    TARGET="refs/remotes/origin/\${REF}"
  fi
  /usr/bin/git checkout --detach "\$TARGET"
fi
RELEASE="\$(/usr/bin/git rev-parse --short HEAD)"
export RELEASE
echo "[sz-deploy] deploying release \$RELEASE (previous images: \$(/usr/bin/docker image ls storyzenic-erp --format '{{.Tag}}' | tr '\\n' ' '))"
COMPOSE=(/usr/bin/docker compose -f docker-compose.prod.yml)
# caddy/conf.d/ratelimit.caddy needs the Caddy build with the rate-limit plugin; stock Caddy exits on it and takes the
# site down. The file is root-created and git-ignored, so its presence decides whether the override is used.
if [ -e caddy/conf.d/ratelimit.caddy ]; then
  for _sz_f in docker-compose.ratelimit.yml Dockerfile.caddy caddy/conf.d/ratelimit.caddy; do
    if [ ! -f "\$_sz_f" ] || [ "\$(stat -c '%u' "\$_sz_f")" != "0" ] || [ -n "\$(find "\$_sz_f" -maxdepth 0 -perm /022 -print -quit)" ]; then
      echo "[sz-deploy] ERROR: rate limiting is enabled, but \$_sz_f is missing, not owned by root, or group or world writable." >&2
      exit 1
    fi
  done
  COMPOSE+=(-f docker-compose.ratelimit.yml)
  "\${COMPOSE[@]}" build caddy
fi
# A broken Caddy config must stop the deploy while the running stack is still untouched.
if ! "\${COMPOSE[@]}" run --rm --no-deps -T caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile; then
  echo "[sz-deploy] ERROR: Caddy refused its configuration; nothing was restarted." >&2
  exit 1
fi
exec "\${COMPOSE[@]}" up -d --build --remove-orphans
WRAP
chown root:root /usr/local/sbin/sz-deploy
chmod 755 /usr/local/sbin/sz-deploy
# The wrapper refuses a checkout the deploy user could rewrite. Make an existing checkout match that rule.
if [ -d "$APP_DIR" ]; then
  chown root:root "$APP_DIR"
  chmod 755 "$APP_DIR"
  for f in docker-compose.prod.yml Dockerfile; do
    if [ -f "$APP_DIR/$f" ]; then
      chown root:root "$APP_DIR/$f"
      chmod 644 "$APP_DIR/$f"
    fi
  done
fi
echo "$DEPLOY_USER ALL=(root) NOPASSWD: /usr/local/sbin/sz-deploy" > "/etc/sudoers.d/90-$DEPLOY_USER"
chmod 440 "/etc/sudoers.d/90-$DEPLOY_USER"
visudo -cf "/etc/sudoers.d/90-$DEPLOY_USER"

# Configure swapfile if not already present (protects an 8GB host from OOM during pg_dump/builds)
if ! swapon --show | grep -q '/swapfile'; then
  fallocate -l "${SWAP_SIZE_GB}G" /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  sysctl -w vm.swappiness=10
fi

# Guard: never disable SSH password auth unless the deploy user has a non-empty authorized_keys file.
# The drop-in is named 00-* because sshd keeps the FIRST value of each keyword (50-cloud-init.conf would beat 99-*).
if [ -s "/home/$DEPLOY_USER/.ssh/authorized_keys" ]; then
  mkdir -p /etc/ssh/sshd_config.d
  cat > /etc/ssh/sshd_config.d/00-storyzenic.conf <<'SSHD'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
X11Forwarding no
MaxAuthTries 4
SSHD
  if ! sshd -t; then
    echo "[hardening] ERROR: sshd configuration test failed; removing drop-in." >&2
    rm -f /etc/ssh/sshd_config.d/00-storyzenic.conf
    exit 1
  fi
  systemctl reload ssh
  effective="$(sshd -T)"
  for expected in "passwordauthentication no" "permitrootlogin no"; do
    if ! grep -qi "^${expected}$" <<<"$effective"; then
      echo "[hardening] ERROR: effective sshd setting '$expected' is not active (another drop-in overrides it)." >&2
      exit 1
    fi
  done
else
  echo "[hardening] WARN: /home/$DEPLOY_USER/.ssh/authorized_keys is empty; keeping SSH config unchanged to prevent lockout." >&2
fi

# Firewall: SSH (rate limited), HTTP, HTTPS only (app:5000 stays internal on the Docker bridge behind Caddy).
# Docker-published ports bypass UFW: never add `ports:` for postgres/app; use the DOCKER-USER chain if you must.
ufw default deny incoming
ufw default allow outgoing
ufw limit 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

systemctl enable --now fail2ban
systemctl enable --now unattended-upgrades
systemctl enable --now chrony

echo "[hardening] Complete. Install Docker from https://get.docker.com, then deploy with: sudo /usr/local/sbin/sz-deploy"
echo "[hardening] Do NOT add $DEPLOY_USER to the docker group (root-equivalent); use the sz-deploy wrapper."
