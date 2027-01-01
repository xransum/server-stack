#!/usr/bin/env bash
# Deploy Prominence II (Fabric 1.20.1) server files into a Pelican Wings server slot.
#
# Run this on gameservers-vm after creating the Pelican server in the panel.
# The script extracts the zip, patches server.properties for port 25566, and
# copies everything into the Wings data directory for the given server UUID.
#
# Usage:
#   bash deploy-prominence-ii.sh <server-uuid> <path-to-zip>
#
# Example:
#   bash deploy-prominence-ii.sh abc123de-f456-... /tmp/prominence-ii.zip
#
# Prerequisites:
#   - Run as root or a user with write access to /var/lib/pelican/volumes/
#   - unzip must be installed (apt install unzip)
#   - The Pelican server must already exist in the panel (so the UUID directory exists)

set -euo pipefail

SERVER_UUID="${1:-}"
ZIP_PATH="${2:-}"

if [[ -z "$SERVER_UUID" || -z "$ZIP_PATH" ]]; then
    echo "usage: $0 <server-uuid> <path-to-zip>"
    exit 1
fi

WINGS_DATA_DIR="/var/lib/pelican/volumes/${SERVER_UUID}"
EXTRACT_TMP="/tmp/prominence-ii-extract-$$"

if [[ ! -d "$WINGS_DATA_DIR" ]]; then
    echo "ERROR: Wings data dir not found: $WINGS_DATA_DIR"
    echo "Create the server in the Pelican panel first so Wings makes the directory."
    exit 1
fi

if [[ ! -f "$ZIP_PATH" ]]; then
    echo "ERROR: zip not found: $ZIP_PATH"
    exit 1
fi

echo "==> Extracting $ZIP_PATH ..."
mkdir -p "$EXTRACT_TMP"
unzip -q "$ZIP_PATH" -d "$EXTRACT_TMP"

SERVER_ROOT="$EXTRACT_TMP/ModdedMCSERVER"
if [[ ! -d "$SERVER_ROOT" ]]; then
    echo "ERROR: expected ModdedMCSERVER/ inside zip, not found"
    rm -rf "$EXTRACT_TMP"
    exit 1
fi

echo "==> Patching server.properties: server-port -> 25566 ..."
# Strip Windows CRLF line endings first, then do the substitution
sed -i 's/\r//' "$SERVER_ROOT/server.properties"
sed -i 's/^server-port=25565$/server-port=25566/' "$SERVER_ROOT/server.properties"
grep "server-port" "$SERVER_ROOT/server.properties"

echo "==> Copying files to $WINGS_DATA_DIR ..."
# rsync preserves permissions; use cp -a if rsync is not available
if command -v rsync &>/dev/null; then
    rsync -a --info=progress2 "$SERVER_ROOT/" "$WINGS_DATA_DIR/"
else
    cp -a "$SERVER_ROOT/." "$WINGS_DATA_DIR/"
fi

echo "==> Cleaning up temp dir ..."
rm -rf "$EXTRACT_TMP"

echo ""
echo "Done. Next steps:"
echo "  1. In Pelican panel, verify the server startup command points to start.sh"
echo "  2. Set Java version to 17 (Temurin) in the egg/server settings"
echo "  3. Set JVM memory: Xmx12G Xms4G (or adjust per available RAM)"
echo "  4. Start the server -- start.sh will auto-download and install Fabric on first run"
echo "  5. Confirm voice chat is listening on UDP 24454 after startup:"
echo "     grep 'voice chat' /var/lib/pelican/volumes/${SERVER_UUID}/logs/latest.log"
