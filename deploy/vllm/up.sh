#!/usr/bin/env bash
# Starts vLLM on an NVIDIA GPU server serving Qwen3.5 9B as "hub-qwen" (OpenAI-compatible API on :8000).
#
#   sudo deploy/vllm/up.sh                           # Hub on this machine
#   sudo VLLM_BIND=10.0.0.12 deploy/vllm/up.sh       # Hub on another machine; 10.0.0.12 = this server's private IP
#
# Settings (environment): VLLM_BIND (127.0.0.1), BASE_MODEL (Qwen/Qwen3.5-9B), MAX_MODEL_LEN (16384),
# MAX_NUM_SEQS (8), GPU_MEM_UTIL (0.90), VLLM_IMAGE, HF_TOKEN. VLLM_API_KEY is generated into deploy/vllm/.env.
# Weights are bf16 (~18 GB): use a 24 GB+ GPU (L4, A10, 4090, A100). For a 16 GB card set BASE_MODEL to an
# AWQ/FP8 build of the model and MAX_NUM_SEQS=4.
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

export VLLM_BIND="${VLLM_BIND:-127.0.0.1}"
case "$VLLM_BIND" in
  0.0.0.0 | "::" | "") die "VLLM_BIND=$VLLM_BIND would expose vLLM on every interface. Use 127.0.0.1 or a private IP." ;;
esac

say "Checking the GPU and Docker"
command -v nvidia-smi >/dev/null || die "nvidia-smi not found: sudo ubuntu-drivers install, then reboot."
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
command -v docker >/dev/null || die "docker not found: sudo apt install -y docker.io docker-compose-v2"
docker compose version >/dev/null 2>&1 || die "docker compose v2 not found: sudo apt install -y docker-compose-v2"
docker info --format '{{json .Runtimes}}' | grep -q nvidia \
  || die "No nvidia runtime: install nvidia-container-toolkit, then: nvidia-ctk runtime configure --runtime=docker && systemctl restart docker"

say "API key"
touch .env && chmod 600 .env
if ! grep -q '^VLLM_API_KEY=' .env; then
  echo "VLLM_API_KEY=$(openssl rand -hex 24)" >> .env
  echo "generated a key in deploy/vllm/.env"
fi
set -a; . ./.env; set +a

say "Network litellm_default"
docker network inspect litellm_default >/dev/null 2>&1 || docker network create litellm_default

say "Starting vLLM (first start downloads the model; this can take 10+ minutes)"
docker compose up -d

state=""
for _ in $(seq 1 120); do
  state="$(docker inspect -f '{{.State.Health.Status}}' vllm 2>/dev/null || true)"
  [ "$state" = "healthy" ] && break
  [ "$state" = "unhealthy" ] && break
  sleep 10
done
[ "$state" = "healthy" ] || { docker compose logs --tail 80 vllm; die "vLLM did not become healthy."; }

say "Smoke test: JSON answer from hub-qwen"
reply="$(curl -fsS --max-time 300 "http://$VLLM_BIND:8000/v1/chat/completions" \
  -H "Authorization: Bearer $VLLM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"hub-qwen","temperature":0,"max_tokens":64,
       "chat_template_kwargs":{"enable_thinking":false},
       "response_format":{"type":"json_object"},
       "messages":[{"role":"user","content":"Return {\"ok\": true} as JSON."}]}')" \
  || die "The chat completion request failed."
echo "$reply" | head -c 600; echo
echo "$reply" | grep -q '"content"' || die "No content in the reply."

if [ "$VLLM_BIND" = "127.0.0.1" ]; then base_url="http://vllm:8000/v1"; else base_url="http://$VLLM_BIND:8000/v1"; fi
say "Done. Put these in the Hub's .env, then: sudo docker compose up -d --build"
cat <<EOT
HUB_LLM_BACKEND=direct
HUB_LLM_BASE_URL=$base_url
HUB_LLM_API_KEY=$VLLM_API_KEY
HUB_MODEL_ALIASES_PATH=config/model_aliases.vllm.yaml
EOT
[ "$VLLM_BIND" = "127.0.0.1" ] || echo "Allow TCP 8000 from the Hub server's IP only (ufw does not apply to Docker ports)."
