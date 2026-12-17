#!/bin/bash
# Save the TF2 server that SteamCMD downloads as one compressed file, so later image
# builds can unpack it instead of downloading from Steam, and all use the same game build.
#
#   docker/make-server-archive.sh /folder/for/archive
#
# Writes /folder/for/archive/tf2-server.tar.zst (about 10 GB). Then build with:
#
#   docker build --build-arg TF2_SOURCE=archive --build-context tf2=/folder/for/archive -t rjbench-public:base .
#
# Needs docker and zstd on the host. The archive holds Valve's server files: keep it private.
set -euo pipefail
out="${1:?usage: make-server-archive.sh <folder>}"
cd "$(dirname "$0")/.."
mkdir -p "$out"
[[ ! -e "$out/tf2-server.tar.zst" ]] || { echo "Archive already exists" >&2; exit 1; }

docker build --target tf2-steam -t rjbench-public:tf2 .
docker run --rm --entrypoint grep rjbench-public:tf2 '"buildid"' /opt/rjbench/server/steamapps/appmanifest_232250.acf
docker run --rm --entrypoint tar rjbench-public:tf2 -cf - -C /opt/rjbench server steamclient.so \
  | zstd -T0 -10 -q -f -o "$out/tf2-server.tar.zst"
ls -l "$out/tf2-server.tar.zst"
sha256sum "$out/tf2-server.tar.zst"
