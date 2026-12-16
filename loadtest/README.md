# Load tests for the public endpoint

[Locust](https://locust.io/) scenarios for the hosted percona-dk server: the REST API (`/search`, `/document`) and the MCP endpoint (`/mcp`, streamable HTTP). They decide the final limits and capacity before launch.

```bash
pip install -e '.[loadtest]'
```

## Scenarios

Every user sends one request per second, so the user count is the request rate.

| # | Scenario | Command | Pass |
|---|---|---|---|
| 1 | Steady load at 10× the expected launch peak, for 30 minutes | `locust -f loadtest/locustfile.py --headless -u 50 -r 5 -t 30m --host $HOST SteadyUser` | p95 < 2 s, no 5xx, no failures |
| 2 | Spike after a launch post: 0 → 50 req/s in 60 s, then a 4-minute hold | `locust -f loadtest/spike.py --headless --host $HOST` | no 5xx, no failures |
| 3 | A scraper walking `/document` without pausing, next to normal users | `locust -f loadtest/locustfile.py --headless -u 11 -r 11 -t 10m --host $HOST SteadyUser ScraperUser` | the scraper gets 429s, nobody else does; the other users' p95 stays < 2 s |
| 4 | Heavy queries: 500 characters, `top_k=20`, version and `source=all` | `locust -f loadtest/locustfile.py --headless -u 10 -r 5 -t 10m --host $HOST HeavyUser` | no failures; note the p95 |

- **Steady users mix their traffic:** 50% REST search, 30% MCP `search_percona_docs` and 20% document reads.
- **Exit code:** at the end of a run the scenario's pass criteria are checked and printed as `PASS:` or `FAIL:` lines, and Locust exits with code 1 if any fails.
- **Busy responses fail the run.** A 429 that says "busy" means the search pool was full (`DK_MAX_CONCURRENT`). It's reported separately from rate-limit 429s, as a capacity problem.
- **Any failure fails the run:** for any user, including MCP tool results that start with `Error:`, lost MCP sessions, uncaught exceptions, and a run that made no requests. The scraper's own 404s and 429s are expected and don't count.
- **Load model:** each user waits for its reply before the next request (a closed loop), so a slow server gets less than the target rate. The `PASS:` line prints the rate actually achieved: compare it with the user count. The first MCP call of each user also sends `initialize`.
- **Single process only:** the 429, busy and 5xx counters live in the Locust process, so `--master`/`--worker` runs give empty checks.
- **Spike settings:** `DK_LT_PEAK_USERS` and `DK_LT_HOLD_S` change the spike's peak and hold time, e.g. for a quick check.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `DK_MCP_URL` | `$HOST/mcp` | The MCP endpoint. Set it when MCP runs on another port, e.g. `http://localhost:8402/mcp`. |
| `DK_LT_SPOOF_IPS` | `1` | Give each simulated user its own `CF-Connecting-IP` from 198.18.0.0/15, a range reserved for benchmarking. |

**Per-client limits and one machine.** Rate limits are per client IP, and every Locust user runs from the same machine. Against a local server started with `DK_TRUST_PROXY_HEADERS=1` and no proxy in front, the spoofed `CF-Connecting-IP` makes each user a separate client, so scenario 3 can run on one machine. Behind Cloudflare that header is replaced with the real address. For scenario 3 against the hosted endpoint, run `ScraperUser` from one machine and `SteadyUser` from another.

## Running locally

```bash
# A small index (one repo, a few minutes)
DATA_DIR=/tmp/dk-lt REPOS=percona/pxb-docs:8.4 INGEST_BLOG=false INGEST_FORUM=false \
  python -m percona_dk.ingest

export DATA_DIR=/tmp/dk-lt DK_TRUST_PROXY_HEADERS=1 DK_HASH_SECRET=loadtest
percona-dk-server --host 127.0.0.1 --port 8000 &
percona-dk-mcp --transport streamable-http --host 127.0.0.1 --port 8402 &

DK_MCP_URL=http://127.0.0.1:8402/mcp \
  locust -f loadtest/locustfile.py --headless -u 5 -r 5 -t 30s --host http://127.0.0.1:8000 SteadyUser
```

On a single laptop the scraper, Locust and both servers share the CPU, so scenario 3's latency check mostly measures the test machine. Use it locally to check the 429 behaviour, and take latency from runs on separate machines.

Wait a minute between runs. The rate-limit window is 60 s, and every run reuses the same spoofed addresses.

## Data

- `queries.txt`: the queries of `eval/golden.jsonl`, with their versions. These are test queries, not user queries.
- `pages.txt`: the expected page paths from the same file, requested as `https://docs.percona.com<path>`. Pages missing from the index return 404, which counts as a success here.
