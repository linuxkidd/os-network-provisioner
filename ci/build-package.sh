#!/bin/sh
# Build the plugin package with OPNsense's plugin framework.
# Runs on FreeBSD or OPNsense (needs pkg and fetch, both in the base system).
#
#   ci/build-package.sh [OUTDIR]     default OUTDIR: ./dist
#
# PLUGINS_REF selects the opnsense/plugins commit or branch used for Mk/,
# Scripts/ and Templates/ (default: master).
set -eu

SRC=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-$SRC/dist}
PLUGINS_REF=${PLUGINS_REF:-master}
WORK=$(mktemp -d /tmp/npv-build.XXXXXX)
trap 'rm -rf "$WORK"' EXIT

echo ">>> Fetching opnsense/plugins framework ($PLUGINS_REF)"
mkdir -p "$WORK/plugins"
fetch -qo - "https://codeload.github.com/opnsense/plugins/tar.gz/$PLUGINS_REF" |
    tar -C "$WORK/plugins" --strip-components 1 -xzf - '*/Mk/*' '*/Scripts/*' '*/Templates/*'

# The framework expects the plugin at <category>/<name> inside the tree.
mkdir -p "$WORK/plugins/net"
cp -R "$SRC" "$WORK/plugins/net/network-provisioner"
rm -rf "$WORK/plugins/net/network-provisioner/work" "$WORK/plugins/net/network-provisioner/dist"

# Commit and tree hashes for the version file (shown in the GUI). The
# framework reads them with git; take them from git here if it is available,
# else from PLUGIN_HASH / PLUGIN_TREE in the environment (set by CI).
if command -v git >/dev/null && [ -e "$SRC/.git" ]; then
    PLUGIN_HASH=$(git -C "$SRC" rev-parse --short=9 HEAD)
    PLUGIN_TREE=$(git -C "$SRC" rev-parse --short=9 'HEAD^{tree}')
fi

# PLUGIN_DEVEL= builds the release package (os-network-provisioner) rather
# than the framework's -devel flavour. PHP/Python versions only feed the
# version file; passing them avoids warnings on hosts without either.
make -C "$WORK/plugins/net/network-provisioner" package PLUGIN_DEVEL= \
    PLUGIN_HASH="${PLUGIN_HASH:-unknown}" PLUGIN_TREE="${PLUGIN_TREE:-unknown}" \
    PLUGIN_PHP=85 PLUGIN_PYTHON=313

mkdir -p "$OUT"
cp "$WORK"/plugins/net/network-provisioner/work/pkg/*.pkg "$OUT/"
ls -l "$OUT"
