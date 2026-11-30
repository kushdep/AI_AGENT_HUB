# vLLM serving openai/gpt-oss-20b as "hub-gptoss" (OpenAI-compatible API on :8000), sized for one 24 GB
# GPU such as the NVIDIA L4 in an AWS g6.xlarge. Weights (~13 GB, MXFP4) are downloaded on first start into
# /root/.cache/huggingface; mount a volume there so restarts do not download them again.
#
#   docker build -t hub-gptoss deploy/vllm-gptoss
#   docker run -d --gpus all --ipc host -p 127.0.0.1:8000:8000 -e VLLM_API_KEY=... \
#     -v hf-cache:/root/.cache/huggingface hub-gptoss
#
# Or use compose.yaml next to this file. Pin VLLM_IMAGE to the release you tested: gpt-oss needs a recent vLLM.
ARG VLLM_IMAGE=vllm/vllm-openai:latest
FROM ${VLLM_IMAGE}

# Settings; override any of them with -e at run time.
ENV MODEL=openai/gpt-oss-20b \
    SERVED_MODEL_NAME=hub-gptoss \
    MAX_MODEL_LEN=32768 \
    MAX_NUM_SEQS=4 \
    GPU_MEM_UTIL=0.90 \
    EXTRA_ARGS=""

EXPOSE 8000

# The server refuses to start without an API key (VLLM_API_KEY), so it is never open by accident.
HEALTHCHECK --interval=15s --timeout=5s --start-period=120s --retries=80 \
    CMD curl -fsS http://localhost:8000/health || exit 1

# vLLM reads VLLM_API_KEY from the environment. EXTRA_ARGS is for flags such as
# "--reasoning-parser openai_gptoss" if your vLLM version needs it to split reasoning from content.
ENTRYPOINT ["/bin/sh", "-c", "\
    : \"${VLLM_API_KEY:?set VLLM_API_KEY}\"; \
    exec vllm serve \"$MODEL\" \
      --served-model-name \"$SERVED_MODEL_NAME\" \
      --host 0.0.0.0 --port 8000 \
      --max-model-len \"$MAX_MODEL_LEN\" \
      --max-num-seqs \"$MAX_NUM_SEQS\" \
      --gpu-memory-utilization \"$GPU_MEM_UTIL\" \
      --enable-prefix-caching \
      $EXTRA_ARGS"]
