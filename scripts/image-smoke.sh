#!/usr/bin/env bash
# Start an image the way the lab does and check it answers: the gateway on /healthz, the
# agents with their agent card (and the payment-hold agent refusing anonymous calls). Used by build-image.yml and deploy-lab.yml.
# Usage: scripts/image-smoke.sh <image> a2agw|a2agw-echo|a2agw-payment-hold|a2agw-chat|a2agw-model
set -euo pipefail
image="$1"; kind="$2"; name="smoke-$kind-$$"
trap 'docker rm -f "$name" > /dev/null 2>&1 || true' EXIT
if [ "$kind" = a2agw ]; then
  docker run -d --name "$name" -p 18080:8080 --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges \
    -e A2AGW_TENANT_ID=ci -e 'A2AGW_AUDIENCES=["api://ci"]' "$image" > /dev/null
  path=/healthz; expect='"ok"'
elif [ "$kind" = a2agw-payment-hold ]; then
  docker run -d --name "$name" -p 18080:8080 --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges \
    -e PAYMENT_HOLD_TOKEN=ci -e MCP_GATEWAY_URL=http://mcp.invalid/mcp \
    -e MCP_GATEWAY_SCOPE=api://ci/.default -e MODEL_ENDPOINT=http://model.invalid/v1/ \
    -e MODEL_DEPLOYMENT=ci "$image" > /dev/null
  path=/.well-known/agent-card.json; expect='"name"'
elif [ "$kind" = a2agw-chat ]; then
  docker run -d --name "$name" -p 18080:8080 --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges \
    -e CHAT_PUBLIC_URL=https://chat.invalid -e A2A_GATEWAY_URL=https://gateway.invalid \
    -e A2A_GATEWAY_SCOPE=api://ci/.default -e MODEL_ENDPOINT=http://model.invalid/v1/ \
    -e MODEL_DEPLOYMENT=ci -e SIGN_IN_TENANT_ID=ci -e SIGN_IN_CLIENT_ID=ci "$image" > /dev/null
  path=/; expect='Agent chat'
elif [ "$kind" = a2agw-model ]; then
  docker run -d --name "$name" -p 18080:8080 --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges \
    -e MODELGW_TENANT_ID=ci -e 'MODELGW_AUDIENCES=["api://ci"]' \
    -e 'MODELGW_ENDPOINTS={"ci":"https://model.invalid"}' "$image" > /dev/null
  path=/readyz; expect='true'
else
  docker run -d --name "$name" -p 18080:8080 --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges "$image" > /dev/null
  path=/.well-known/agent-card.json; expect='"name"'
fi
for _ in $(seq 1 30); do
  if out="$(curl -fsS "http://localhost:18080$path" 2>/dev/null)"; then
    if grep -q "$expect" <<< "$out"; then
      if [ "$kind" = a2agw-payment-hold ]; then
        code="$(curl -s -o /dev/null -w '%{http_code}' -X POST http://localhost:18080/ -d '{}')"
        test "$code" = 401 || { echo "$image: anonymous call got $code, want 401"; exit 1; }
        # The multi-hop agents run from the same image (ADR 0016).
        docker run --rm --read-only "$image" python -m payment_hold.specialist --help > /dev/null
      fi
      if [ "$kind" = a2agw-chat ]; then
        code="$(curl -s -o /dev/null -w '%{http_code}' http://localhost:18080/api/me)"
        test "$code" = 401 || { echo "$image: anonymous call got $code, want 401"; exit 1; }
      fi
      if [ "$kind" = a2agw-model ]; then
        code="$(curl -s -o /dev/null -w '%{http_code}' http://localhost:18080/v1/models)"
        test "$code" = 401 || { echo "$image: anonymous call got $code, want 401"; exit 1; }
        # Real encoding files, read without a network: a word is fewer tokens than bytes.
        docker run --rm --read-only --network none "$image" python -c "
from pathlib import Path
from modelgw.tokens import FILES, load
counters = load(Path('/app/tokenizers'))
assert set(counters) == set(FILES), counters
assert all(c('payment') < 7 for c in counters.values())"
      fi
      echo "$image: $path ok"; exit 0
    fi
  fi
  sleep 1
done
docker logs "$name"; echo "$image: $path did not answer"; exit 1
