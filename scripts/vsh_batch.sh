#!/usr/bin/env bash
# Run every file in a folder through the vehicle-service-history workflow, PAR files at a time (default 1:
# Docling OCR and the vision model run on this Mac, and several scanned PDFs at once fill its RAM), and save each result as vsh-results/<name>.json and its report as
# vsh-results/<name>.pdf. Run from the repo root:  bash scripts/vsh_batch.sh ["<folder>"]
# FROM="BYD.pdf" bash scripts/vsh_batch.sh  starts at that file (in the order the table prints).
# vsh-results/ holds customer data and is gitignored.
set -u
DIR="${1:-$HOME/Documents/Service Histories}"
API="${VSH_API:-http://localhost:8080}"
T=$(grep '^GATEWAY_TOKEN=' .env | cut -d= -f2-)
OUT=vsh-results
mkdir -p "$OUT"
# Headers from a private file, so the token is not on the command line (visible to ps).
HF=$(mktemp); chmod 600 "$HF"; trap 'rm -f "$HF"' EXIT
printf 'Authorization: Bearer %s\nX-Tenant-Id: acme\nX-User-Id: user-1\nX-Roles: tenant.admin\n' "$T" > "$HF"
H=(-H "@$HF")
FROM="${FROM:-}"
PAR="${PAR:-1}"

printf '%-34s %-6s %6s %7s  %s\n' FILE HTTP SECS VISITS REPORT
run_one() {
  local f="$1" name stem json s code visits rid rid_err=""
  name=$(basename "$f"); stem="${name%.*}"; stem="${stem%% }"; json="$OUT/$stem.json"
  s=$SECONDS
  rm -f "$json" "$OUT/$stem.pdf"  # a timed-out curl writes nothing, so an old result would show as this run's
  code=$(curl -sS -X POST "$API/v1/workflows/vehicle-service-history/invoke" "${H[@]}" \
    -H "Idempotency-Key: vsh-batch-$(uuidgen)" \
    -F "documents=@$f" --max-time 960 -o "$json" -w '%{http_code}')
  visits=$(jq -r '.output.history.service_visits | length' "$json" 2>/dev/null || echo "-")
  rid=$(jq -r '.output.report.report_id // empty' "$json" 2>/dev/null)
  [ -z "$rid" ] && rid_err=$(jq -r '[.steps[]|select(.status=="failed")|.error.code? // (.error|tostring)][0] // empty' "$json" 2>/dev/null)
  if [ -n "$rid" ]; then
    curl -sS "$API/v1/service-history/reports/$rid/pdf" "${H[@]}" -o "$OUT/$stem.pdf" --max-time 120
  fi
  printf '%-34.34s %-6s %6d %7s  %s\n' "$name" "$code" $((SECONDS - s)) "$visits" "${rid:-no report ${rid_err:-}}"
}

n=0
for f in "$DIR"/*.{xlsx,xls,pdf,PDF,docx}; do
  [ -e "$f" ] || continue
  if [ -n "$FROM" ]; then [ "$(basename "$f")" = "$FROM" ] && FROM="" || continue; fi
  run_one "$f" &
  n=$((n + 1))
  if [ $((n % PAR)) -eq 0 ]; then wait; echo "--- batch $((n / PAR)) done"; fi
done
wait
