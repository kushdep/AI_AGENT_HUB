# Engineering SLOs and recovery targets

**Status:** Owner-approved engineering gates (D-049, D-053). These are **not** customer contractual SLAs unless Product republishes them as such.

## Capacity gate (D-049)

| Metric | Target |
|--------|--------|
| Default `max_concurrent_runs` | 20 |
| Capacity driver concurrency | 100 |
| Run success rate | ≥ 99% |
| p95 time to first token | ≤ 5 s |

Run: `python tests/capacity/run.py --identities <private.json> --output /tmp/capacity.json`  
Defaults come from `config/targets.yaml`.

## Recovery (D-053)

| Objective | Target | How |
|-----------|--------|-----|
| RPO | ≤ 15 minutes | Postgres custom backups at least every 15 minutes (`agent-hub backup`) |
| RTO | ≤ 2 hours | Restore into an empty database (`agent-hub restore`) and pass readiness |

Dedicated per-tenant databases are **out of v1** (D-052); isolation is shared Postgres + RLS.

## Sandbox (D-051)

Production default runtime is **gVisor `runsc`**. Operators may set `HUB_SANDBOX_RUNTIME=kata-runtime` where Kata is installed.
