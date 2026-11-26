#!/bin/sh
# Build a single OCI image index for compatible Podman runtimes. No credentials.
set -eu
cd "$(dirname "$0")/../.."
index=${1:-localhost/altoguarda-paper:portable}
case "$index" in -*|'') exit 2;; esac
podman build --format oci --platform linux/arm64,linux/amd64 \
  --manifest "$index" -f Containerfile.paper .
podman manifest inspect "$index" | python3 -c '
import json,sys
m=json.load(sys.stdin)
p=[(r["platform"]["os"],r["platform"]["architecture"]) for r in m["manifests"]]
if sorted(p)!=[("linux","amd64"),("linux","arm64")]:sys.exit("unexpected platforms: "+str(p))
print("OCI platforms:",p)'
