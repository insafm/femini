#!/bin/bash
set -euo pipefail

# Complete setup script for cloudflared tunnel (femini: 2736bd4f-a97c-4397-852e-a698c198233d)
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$PROJECT_ROOT/.env"

# 1. Install cloudflared if missing
if ! command -v cloudflared >/dev/null 2>&1; then
    echo "Installing cloudflared..."
    sudo rm -f /etc/apt/sources.list.d/cloudflared.list
    ARCH="$(dpkg --print-architecture)"
    TMP_DEB="$(mktemp /tmp/cloudflared.XXXXXX.deb)"
    curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${ARCH}.deb" -o "$TMP_DEB"
    sudo dpkg -i "$TMP_DEB"
    rm -f "$TMP_DEB"
else
    echo "cloudflared is already installed: $(cloudflared --version)"
fi

# 2. Save CLOUDFLARED_TOKEN to .env if provided as arg or prompted
TOKEN="${1:-${CLOUDFLARED_TOKEN:-}}"
if [ -z "$TOKEN" ]; then
    read -rsp "Enter your Cloudflare tunnel token (from 'cloudflared tunnel run --token <token>'): " TOKEN
    echo
fi

if [ -z "$TOKEN" ]; then
    echo "Error: No token provided."
    exit 1
fi

if [ -f "$ENV_FILE" ] && grep -q '^CLOUDFLARED_TOKEN=' "$ENV_FILE"; then
    sed -i "s|^CLOUDFLARED_TOKEN=.*|CLOUDFLARED_TOKEN=$TOKEN|" "$ENV_FILE"
else
    printf '\nCLOUDFLARED_TOKEN=%s\n' "$TOKEN" >> "$ENV_FILE"
fi

echo "Saved CLOUDFLARED_TOKEN to $ENV_FILE."
echo "Setup complete! Run the server + tunnel with:"
echo "  ./run_local.sh -hc"
