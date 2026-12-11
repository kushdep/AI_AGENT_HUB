# ==========================================================================
# One-cell setup: Qwen3.5 vision LLM (vLLM, GPU 0) + Docling parser (GPU 1),
# all exposed through ONE ngrok URL (a single tunnel; free ngrok allows one domain):
#   <url>/v1/...  -> vLLM (OpenAI-compatible API, model Qwen/Qwen3.5-4B)
#   <url>/parse   -> Docling: a file upload returns {"markdown": ...};
#                    a docling-serve JSON body (what the Hub's doc.parse sends) goes to docling-serve
#   <url>/v1/convert/... -> docling-serve directly (same as the JSON form of /parse)
# Safe to re-run: it stops old processes and tunnels first.
# ==========================================================================
import os, subprocess, sys, time

MODEL = "Qwen/Qwen3.5-4B"
NGROK_SECRET_NAME = "NGROK_TOKEN"  # Add-ons -> Secrets in Kaggle; keeps the token out of the saved notebook

def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def wait_until_healthy(name, url, proc, timeout_s, log_file):
    """Poll a health URL until it answers 200, the process dies, or we time out."""
    import requests
    start = time.time()
    while time.time() - start < timeout_s:
        if proc.poll() is not None:
            lines = open(log_file).read().splitlines()
            # The root cause is usually above the long traceback, so show error lines first
            errors = [l for l in lines if "Error" in l and "File \"" not in l][-10:]
            raise RuntimeError(f"{name} crashed. Error lines:\n" + "\n".join(errors)
                               + "\n\nLast log lines:\n" + "\n".join(lines[-15:]))
        try:
            if requests.get(url, timeout=2).ok:
                log(f"{name} is ready ({time.time() - start:.0f}s)")
                return
        except requests.ConnectionError:
            pass
        time.sleep(2)
    raise RuntimeError(f"{name} did not start within {timeout_s}s. Check {log_file}")


# ---------- 1. Install dependencies ----------
log("Installing packages (pip dependency warnings about other Kaggle packages are harmless)...")
subprocess.run([sys.executable, "-m", "pip", "install", "-q",
                # older docling-jobkit crashes on startup with new docling ("The pipeline None is not implemented")
                "vllm>=0.17.0", "docling", "docling-serve>=1.41.0", "docling-jobkit>=3.10.0", "fastapi", "uvicorn", "python-multipart", "pyngrok", "httpx"],
               check=True)

import requests
from pyngrok import ngrok

# ---------- 2. Stop anything left over from a previous run ----------
log("Stopping old vLLM / Docling processes and tunnels (if any)...")
subprocess.run(["pkill", "-f", "vllm serve"])
subprocess.run(["pkill", "-f", "VLLM::EngineCore"])  # vLLM's engine child process keeps GPU memory if left running
subprocess.run(["pkill", "-f", "uvicorn docling_server"])
subprocess.run(["pkill", "-f", "docling-serve run"])
subprocess.run(["pkill", "-f", "cloudflared"])  # from the earlier Cloudflare attempt, if it is still running
ngrok.kill()

# Wait until GPU 0 is actually free, otherwise the new vLLM fails with not enough memory
for _ in range(30):
    used = int(subprocess.run(["nvidia-smi", "-i", "0", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                              capture_output=True, text=True).stdout.strip() or 0)
    if used < 1000:
        break
    time.sleep(2)
else:
    raise RuntimeError(f"GPU 0 still has {used} MiB in use. Restart the session (Run -> Restart) and run again.")
log(f"GPU 0 is free ({used} MiB used)")

# ---------- 3. Start vLLM on GPU 0 ----------
log(f"Starting vLLM with {MODEL} on GPU 0 (first run downloads ~9 GB; expect ~10 min)...")
vllm_proc = subprocess.Popen(
    ["vllm", "serve", MODEL,
     "--port", "8001",
     "--dtype", "half",                    # T4 has no bf16 support
     "--max-model-len", "16384",           # the 262K default does not fit in 15 GB
     "--gpu-memory-utilization", "0.90",
     "--max-num-seqs", "16",               # the default of 256 exceeds the Mamba cache that fits on a T4
     "--enforce-eager",                    # skip CUDA graph capture: faster startup, somewhat slower generation
     "--attention-backend", "TRITON_ATTN"],  # FlashInfer's attention kernels fail to build on T4 (sm75)
    env={**os.environ, "CUDA_VISIBLE_DEVICES": "0",
         "VLLM_USE_FLASHINFER_SAMPLER": "0"},  # FlashInfer's sampler fails to compile on T4 (sm75); use PyTorch's
    stdout=open("vllm.log", "w"), stderr=subprocess.STDOUT,
)

# ---------- 4. Write the Docling + proxy server ----------
SERVER_CODE = r'''
import os, tempfile
import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from docling.document_converter import DocumentConverter

app = FastAPI(title="Docling Parser + LLM proxy")
converter = DocumentConverter()  # layout/OCR models load on the first request

ALLOWED = {".pdf", ".docx", ".png", ".jpg", ".jpeg", ".tiff", ".bmp"}


@app.get("/health")
def health():
    return {"status": "ok"}


def to_markdown(data: bytes, suffix: str) -> str:
    # Docling detects the format from the extension, so keep the original suffix
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(data)
        path = tmp.name
    try:
        return converter.convert(path).document.export_to_markdown()
    finally:
        os.unlink(path)


@app.post("/parse")
async def parse(request: Request):
    # The Hub's doc.parse sends docling-serve's JSON body and needs its full response (page stats, tables)
    if request.headers.get("content-type", "").startswith("application/json"):
        return await forward(request, "http://localhost:5001/v1/convert/source")

    # Otherwise a multipart upload with a "file" field (client.py): return plain Markdown
    form = await request.form()
    file = form.get("file")
    if file is None or not hasattr(file, "read"):
        raise HTTPException(400, 'Send a multipart upload with a "file" field, or a docling-serve JSON body.')
    suffix = os.path.splitext(file.filename or "")[1].lower()
    if suffix not in ALLOWED:
        raise HTTPException(400, f"Unsupported file type '{suffix}'. Allowed: {sorted(ALLOWED)}")
    try:
        # Conversion is slow and blocking, so run it off the event loop
        return {"markdown": await run_in_threadpool(to_markdown, await file.read(), suffix)}
    except Exception as e:
        raise HTTPException(500, f"Conversion failed: {e}")


# The tunnel exposes only this app (port 8000), so it forwards the other services behind it.
# shortcut: no streaming support; add StreamingResponse if you ever need stream=True.
async def forward(request: Request, url: str) -> Response:
    headers = {"content-type": request.headers.get("content-type", "application/json")}
    if "x-api-key" in request.headers:
        headers["x-api-key"] = request.headers["x-api-key"]
    async with httpx.AsyncClient(timeout=900) as client:
        r = await client.request(request.method, url, content=await request.body(), headers=headers)
    return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))


# Must be registered before the /v1 catch-all below: FastAPI matches routes in order.
@app.api_route("/v1/convert/{path:path}", methods=["GET", "POST"])
async def docling_serve_proxy(path: str, request: Request):
    return await forward(request, f"http://localhost:5001/v1/convert/{path}")


@app.api_route("/v1/{path:path}", methods=["GET", "POST"])
async def llm_proxy(path: str, request: Request):
    return await forward(request, f"http://localhost:8001/v1/{path}")
'''
with open("docling_server.py", "w") as f:
    f.write(SERVER_CODE)
log("Wrote docling_server.py")

# ---------- 5. Start Docling on GPU 1 (in parallel with vLLM loading) ----------
log("Starting Docling server on GPU 1...")
docling_proc = subprocess.Popen(
    ["uvicorn", "docling_server:app", "--host", "0.0.0.0", "--port", "8000"],
    env={**os.environ, "CUDA_VISIBLE_DEVICES": "1"},
    stdout=open("docling.log", "w"), stderr=subprocess.STDOUT,
)

log("Starting docling-serve (the Hub's doc.parse API) on GPU 1...")
docling_serve_proc = subprocess.Popen(
    ["docling-serve", "run", "--host", "127.0.0.1", "--port", "5001"],
    env={**os.environ, "CUDA_VISIBLE_DEVICES": "1",
         "DOCLING_SERVE_MAX_SYNC_WAIT": "600"},  # default 120s is too short for long scanned PDFs
    stdout=open("docling_serve.log", "w"), stderr=subprocess.STDOUT,
)

wait_until_healthy("docling-serve", "http://localhost:5001/health", docling_serve_proc, 300, "docling_serve.log")
wait_until_healthy("Docling", "http://localhost:8000/health", docling_proc, 300, "docling.log")
wait_until_healthy("vLLM", "http://localhost:8001/health", vllm_proc, 1500, "vllm.log")

# Smoke test: some kernels only build on the first real request, so make one before opening the tunnel
r = requests.post("http://localhost:8001/v1/chat/completions", timeout=300, json={
    "model": MODEL, "max_tokens": 5, "messages": [{"role": "user", "content": "Say OK"}],
    "chat_template_kwargs": {"enable_thinking": False}})
if not r.ok:
    errors = [l for l in open("vllm.log").read().splitlines() if "Error" in l and "File \"" not in l][-10:]
    raise RuntimeError(f"vLLM test request failed (HTTP {r.status_code}). Error lines:\n" + "\n".join(errors))
log(f"vLLM test request OK: {r.json()['choices'][0]['message']['content']!r}")

# ---------- 6. Open ONE ngrok tunnel to the FastAPI app (port 8000) ----------
# Only one tunnel: two tunnels on the free plan share one domain and traffic goes to the wrong port.
try:
    from kaggle_secrets import UserSecretsClient
    ngrok.set_auth_token(UserSecretsClient().get_secret(NGROK_SECRET_NAME))
except Exception as e:
    raise RuntimeError(f"Add your ngrok token as a Kaggle secret named {NGROK_SECRET_NAME} "
                       f"(Add-ons -> Secrets) and attach it to this notebook. Details: {e}")

public_url = ngrok.connect(8000).public_url

# Self-check: the public URL must reach the FastAPI app
for _ in range(15):
    try:
        if requests.get(f"{public_url}/health", timeout=5).ok:
            break
    except requests.RequestException:
        pass
    time.sleep(2)
else:
    raise RuntimeError(f"{public_url}/health is not reachable through ngrok")

log(f"Tunnel is up: {public_url}")
print(f'\nclient.py:\n  LLM_BASE_URL = "{public_url}/v1"\n  DOCLING_URL  = "{public_url}/parse"\n  MODEL        = "{MODEL}"')
print(f'\nHub .env:\n  HUB_LLM_BASE_URL={public_url}/v1\n  HUB_DOCLING_BASE_URL={public_url}')
