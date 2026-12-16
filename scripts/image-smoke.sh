#!/usr/bin/env bash
# Start an image the way the lab does and check it answers: the gateway on /healthz, the
# echo agent with its agent card. Used by build-image.yml and deploy-lab.yml.
# Usage: scripts/image-smoke.sh <image> a2agw|a2agw-echo
set -euo pipefail
image="$1"; kind="$2"; name="smoke-$kind-$$"
trap 'docker rm -f "$name" > /dev/null 2>&1 || true' EXIT
if [ "$kind" = a2agw ]; then
  docker run -d --name "$name" -p 18080:8080 --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges \
    -e A2AGW_TENANT_ID=ci -e 'A2AGW_AUDIENCES=["api://ci"]' "$image" > /dev/null
  path=/healthz; expect='"ok"'
else
  docker run -d --name "$name" -p 18080:8080 --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges "$image" > /dev/null
  path=/.well-known/agent-card.json; expect='"name"'
fi
for _ in $(seq 1 30); do
  if out="$(curl -fsS "http://localhost:18080$path" 2>/dev/null)"; then
    if grep -q "$expect" <<< "$out"; then echo "$image: $path ok"; exit 0; fi
  fi
  sleep 1
done
docker logs "$name"; echo "$image: $path did not answer"; exit 1
