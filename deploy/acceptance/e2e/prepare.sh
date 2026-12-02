#!/bin/sh
# Build RITSU managed-stack directories for NetboxMCP / ObsidianMCP from local checkouts, with
# synthetic backends in the same compose project (the host firewall blocks container -> host
# traffic, so a backend must live in the project). Nothing here touches a real NetBox/vault.
#
#   prepare.sh <NetboxMCP checkout> <ObsidianMCP checkout> <output dir>
#
# Copy <output dir>/{netbox,obsidian} to the stacks root (owner: admin user, group: helper group,
# dirs 2750, files 0640), add both names to managed_stacks, then `docker compose up -d --build`.
# All secrets below are fake values for the mock backends only.
set -eu
[ $# -eq 3 ] || { echo "usage: $0 <NetboxMCP> <ObsidianMCP> <outdir>" >&2; exit 2; }
here=$(cd "$(dirname "$0")" && pwd)
nb=$1; ob=$2; out=$3
mkdir -p "$out/netbox" "$out/obsidian"
for f in server.py Dockerfile requirements.txt compose.yml; do
  cp "$nb/$f" "$out/netbox/$f"; cp "$ob/$f" "$out/obsidian/$f"
done
cp "$nb/tests/mock_netbox.py" "$out/netbox/mock_netbox.py"
cp "$here/Dockerfile.mock-netbox" "$out/netbox/Dockerfile.mock"
cp "$here/mock_webdav.py" "$here/Dockerfile.mock-webdav" "$out/obsidian/"
mv "$out/obsidian/Dockerfile.mock-webdav" "$out/obsidian/Dockerfile.mock"
# Stack files are 0640 (admin:helper); the container's non-root user must still be able to read the
# app. Needed until the upstream Dockerfiles carry --chmod themselves.
for s in netbox obsidian; do
  sed -i 's|^COPY server.py \.|COPY --chmod=0644 server.py .|' "$out/$s/Dockerfile"
done
cat >> "$out/netbox/compose.yml" <<'YML'

  mock-netbox:
    build:
      context: .
      dockerfile: Dockerfile.mock
    restart: unless-stopped
YML
cat >> "$out/obsidian/compose.yml" <<'YML'

  mock-webdav:
    build:
      context: .
      dockerfile: Dockerfile.mock
    restart: unless-stopped
YML
cat > "$out/netbox/.env" <<'ENV'
NETBOX_URL=http://mock-netbox:8000
NETBOX_TOKEN_RO=nbt_testtoken.testsecret
NETBOX_TOKEN_RW=
ALLOW_WRITE=false
ENV
cat > "$out/obsidian/.env" <<'ENV'
WEBDAV_BASE_URL=http://mock-webdav:8000/
WEBDAV_USERNAME=e2e
WEBDAV_PASSWORD=e2e-pass
ALLOW_WRITE=false
ALLOW_UPDATE=false
ENV
echo "prepared: $out/netbox $out/obsidian"
