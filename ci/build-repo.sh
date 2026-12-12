#!/bin/sh
# Turn built packages into a signed pkg repository plus a small web site.
# Runs on FreeBSD or OPNsense (needs pkg).
#
#   ci/build-repo.sh PKGDIR SITEDIR KEYFILE
#
# SITEDIR gets: repo/ (catalog and packages), networkprovisioner.conf,
# networkprovisioner.pub and index.html. KEYFILE is the RSA private key
# that signs the catalog.
set -eu

PKGDIR=$1
SITE=$2
KEY=$3
SRC=$(cd "$(dirname "$0")/.." && pwd)

mkdir -p "$SITE/repo/All"
cp "$PKGDIR"/*.pkg "$SITE/repo/All/"
pkg repo "$SITE/repo" "$KEY"
openssl rsa -in "$KEY" -pubout -out "$SITE/networkprovisioner.pub" 2>/dev/null
cmp -s "$SITE/networkprovisioner.pub" "$SRC/repo/networkprovisioner.pub" || {
    echo "!!! signing key does not match repo/networkprovisioner.pub" >&2
    exit 1
}
cp "$SRC/repo/networkprovisioner.conf" "$SRC/repo/index.html" "$SITE/"
touch "$SITE/.nojekyll"
find "$SITE" -type f | sort
