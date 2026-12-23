#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
LIB=${SQLPP_LIBRARY:-/tmp/libsqlpp.so}
LIBDIR=$(dirname "$(readlink -f "$LIB")")
mkdir -p "$ROOT/node/build"
NODE_INCLUDE=${NODE_INCLUDE:-/usr/include/node}
cc -shared -fPIC -O2 -I"$NODE_INCLUDE" -I"$ROOT/include" \
  "$ROOT/node/sqlpp_addon.c" \
  -L"$LIBDIR" -lsqlpp -Wl,-rpath,"$LIBDIR" \
  -o "$ROOT/node/build/sqlpp.node"
echo "built $ROOT/node/build/sqlpp.node"
