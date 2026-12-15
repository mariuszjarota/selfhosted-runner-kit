#!/usr/bin/env bash
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="/opt/selfhosted-runner-kit"
[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }
. /etc/os-release
[[ "${ID:-}" == debian || "${ID:-}" == ubuntu ]] || { echo "Debian/Ubuntu only."; exit 1; }
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl gnupg openssl python3 util-linux
if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL "https://download.docker.com/linux/${ID}/gpg" -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/${ID} $(. /etc/os-release && echo "$VERSION_CODENAME") stable" >/etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker
TOTAL_KB="$(awk '/MemTotal/ {print $2}' /proc/meminfo)"
if (( TOTAL_KB <= 2097152 )) && ! swapon --show | grep -q .; then
  fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile; mkswap /swapfile; swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi
mkdir -p "$DIR/data"
cp -a "$ROOT/." "$DIR/"
cd "$DIR"
if [[ ! -f .env ]]; then
  cp .env.example .env
  sed -i "s|^SESSION_SECRET=.*|SESSION_SECRET=$(openssl rand -hex 48)|" .env
  read -rsp "Set master password (minimum 12 characters): " MASTER_PASSWORD; echo
  [[ ${#MASTER_PASSWORD} -ge 12 ]] || { unset MASTER_PASSWORD; echo "Password too short."; exit 1; }
  docker compose build panel
  HASH="$(printf '%s' "$MASTER_PASSWORD" | docker run --rm -i --entrypoint python selfhosted-runner-kit:local -c 'import sys; from argon2 import PasswordHasher; print(PasswordHasher().hash(sys.stdin.read()))')"
  unset MASTER_PASSWORD
  sed -i "s|^MASTER_PASSWORD_HASH=.*|MASTER_PASSWORD_HASH=$HASH|" .env
fi
docker compose build panel
if grep -q '^TOKEN_ENCRYPTION_KEY=CHANGE_ME' .env || ! grep -q '^TOKEN_ENCRYPTION_KEY=' .env; then
  ENC_KEY="$(docker run --rm --entrypoint python selfhosted-runner-kit:local -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
  if grep -q '^TOKEN_ENCRYPTION_KEY=' .env; then
    sed -i "s|^TOKEN_ENCRYPTION_KEY=.*|TOKEN_ENCRYPTION_KEY=$ENC_KEY|" .env
  else
    echo "TOKEN_ENCRYPTION_KEY=$ENC_KEY" >>.env
  fi
fi
chmod 600 .env
install -m 0644 systemd/selfhosted-runner-kit-prune.service /etc/systemd/system/
install -m 0644 systemd/selfhosted-runner-kit-prune.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now selfhosted-runner-kit-prune.timer
docker compose up -d
python3 "$DIR/scripts/updater.py" install-helper
printf '\n'
read -r -p "Enable guided Cloudflare Tunnel remote access now? [y/N] " REMOTE_ACCESS
if [[ "$REMOTE_ACCESS" == [yY] ]]; then
  if ! bash "$DIR/scripts/remote-access.sh" install; then
    echo "Remote access setup failed. The panel remains installed; review the error and retry with: sudo bash $DIR/scripts/remote-access.sh install"
    exit 1
  fi
else
  echo "Installed in local-only mode at http://127.0.0.1:8080."
  echo "Enable remote access later with: sudo bash $DIR/scripts/remote-access.sh install"
fi
