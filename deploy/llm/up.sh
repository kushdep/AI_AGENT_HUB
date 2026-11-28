#!/usr/bin/env bash
# Starts Ollama on an NVIDIA GPU server and prepares the hub-qwen model for the Hub (HUB_LLM_BACKEND=direct).
#
#   sudo deploy/llm/up.sh                                  # Hub on this machine
#   sudo OLLAMA_BIND=10.0.0.12 deploy/llm/up.sh            # Hub on another machine; 10.0.0.12 = this server's private IP
#
# Settings (environment): OLLAMA_BIND (127.0.0.1), BASE_MODEL (qwen3.5:9b), OLLAMA_NUM_PARALLEL (4),
# OLLAMA_CONTEXT_LENGTH (16384), OLLAMA_KEEP_ALIVE (30m), OLLAMA_IMAGE (ollama/ollama:latest).
# Safe to run again: it skips what is already in place and rebuilds hub-qwen from Modelfile.hub-qwen.
set -euo pipefail

cd "$(dirname "$0")"

BASE_MODEL="${BASE_MODEL:-qwen3.5:9b}"
MODEL="hub-qwen"
export OLLAMA_BIND="${OLLAMA_BIND:-127.0.0.1}"
NETWORK="litellm_default"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

case "$OLLAMA_BIND" in
  0.0.0.0 | "::" | "") die "OLLAMA_BIND=$OLLAMA_BIND would expose Ollama (no auth) on every interface. Use 127.0.0.1 or a private IP." ;;
esac

say "Checking the GPU and Docker"
command -v nvidia-smi >/dev/null || die "nvidia-smi not found: install the NVIDIA driver (sudo ubuntu-drivers install, then reboot)."
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
command -v docker >/dev/null || die "docker not found: sudo apt install -y docker.io docker-compose-v2"
docker compose version >/dev/null 2>&1 || die "docker compose v2 not found: sudo apt install -y docker-compose-v2"
docker info --format '{{json .Runtimes}}' | grep -q nvidia \
  || die "Docker has no nvidia runtime: install the NVIDIA Container Toolkit, then run: nvidia-ctk runtime configure --runtime=docker && systemctl restart docker"

say "Network $NETWORK"
docker network inspect "$NETWORK" >/dev/null 2>&1 || docker network create "$NETWORK"

say "Starting Ollama (published on $OLLAMA_BIND:11434)"
docker compose up -d

say "Waiting for Ollama to become healthy"
for _ in $(seq 1 60); do
  state="$(docker inspect -f '{{.State.Health.Status}}' ollama 2>/dev/null || true)"
  [ "$state" = "healthy" ] && break
  sleep 2
done
[ "$state" = "healthy" ] || { docker compose logs --tail 50 ollama; die "Ollama did not become healthy."; }

say "Checking that Ollama sees the GPU"
if docker compose logs ollama 2>&1 | grep -qiE 'inference compute.*(cuda|nvidia)'; then
  docker compose logs ollama 2>&1 | grep -iE 'inference compute' | tail -1
else
  echo "WARNING: no CUDA device in the Ollama log; it may be running on CPU. Check: docker compose -f deploy/llm/compose.yaml logs ollama"
fi

say "Pulling $BASE_MODEL (about 6-7 GB the first time)"
docker compose exec -T ollama ollama pull "$BASE_MODEL"

say "Creating $MODEL from Modelfile.hub-qwen (FROM $BASE_MODEL)"
sed "s|^FROM .*|FROM $BASE_MODEL|" Modelfile.hub-qwen \
  | docker compose exec -T ollama sh -c 'cat > /tmp/hub-qwen.Modelfile'
docker compose exec -T ollama ollama create "$MODEL" -f /tmp/hub-qwen.Modelfile

say "Smoke test: JSON answer from $MODEL over the OpenAI-compatible API"
reply="$(curl -fsS --max-time 300 "http://$OLLAMA_BIND:11434/v1/chat/completions" \
  -H 'Content-Type: application/json' \
  -d "{\"model\":\"$MODEL\",\"temperature\":0,\"max_tokens\":64,\"reasoning_effort\":\"none\",
       \"response_format\":{\"type\":\"json_object\"},
       \"messages\":[{\"role\":\"user\",\"content\":\"Return {\\\"ok\\\": true} as JSON.\"}]}")" \
  || die "The chat completion request failed."
echo "$reply" | head -c 600; echo
echo "$reply" | grep -q '"content"' || die "No content in the reply."

docker compose exec -T ollama ollama ps

if [ "$OLLAMA_BIND" = "127.0.0.1" ]; then
  base_url="http://ollama:11434/v1"
else
  base_url="http://$OLLAMA_BIND:11434/v1"
fi

say "Done. Put these in the Hub's .env, then: sudo docker compose up -d --build"
cat <<EOF
HUB_LLM_BACKEND=direct
HUB_LLM_BASE_URL=$base_url
HUB_MODEL_ALIASES_PATH=config/model_aliases.local.yaml
EOF
if [ "$OLLAMA_BIND" != "127.0.0.1" ]; then
  echo
  echo "Allow TCP 11434 from the Hub server's IP only, in the cloud firewall / security group (ufw does not apply to Docker ports)."
fi
