# Percona Developer Knowledge (percona-dk)

> **Status:** Fully functional. 22 doc repos across 7 stacks, plus the Percona Community blog and the Percona forums. MCP + REST API working. Supports Markdown and reStructuredText. With community interest, this could grow into an official Percona developer resource.

**percona-dk is a ground-truth Percona lookup for AI coding agents.** When an agent - Claude Code, Cursor, Copilot, Codex, or any MCP/HTTP client - writes the install scripts, Ansible playbooks, Terraform, Kubernetes operator CRs, `my.cnf`/`mongod.conf`, Dockerfiles, or runbooks that stand up and operate Percona software, it calls percona-dk to ground each Percona-specific fact in current, version-correct, cited documentation instead of training-data memory.

It ingests three kinds of Percona knowledge - official docs from 22 GitHub repos, ~280 [percona.community](https://percona.community/blog/) blog posts, and ~16,000 [forums.percona.com](https://forums.percona.com) threads - chunks and embeds them locally, and serves them over [MCP](https://modelcontextprotocol.io/) and a REST API. Everything runs on your machine: no API keys, no scraping.

## Why an agent needs this

AI coding agents increasingly write the code that deploys and operates databases. That output is **executable and it ships to real infrastructure** - so the failure mode that matters isn't "the agent sounds unsure," it's **confident, plausible, and wrong**: a package name from the wrong repo, a flag removed two releases ago, a config key that's valid on 8.0 but gone on 8.4, an operator CR field that was renamed. It looks right. It runs. Then a node won't rejoin the cluster, or a backup turns out to be silently unrestorable.

Three things push an agent toward that failure mode, and percona-dk addresses each:

- **No web in the loop.** Most code generation happens with no web search - in an IDE, in CI, in a headless pipeline. The agent generates from training data, which has a cutoff and no Percona-specific grounding. percona-dk is a single tool call that returns the current answer, cited. **This is the case it's built for.**
- **Training data blurs versions and leans upstream.** Models absorb far more upstream MySQL/MongoDB/PostgreSQL than Percona's specific deltas, and they blur 8.0 vs 8.4 syntax. Pass `version="8.4"` and every chunk - plus the resolved `docs.percona.com/...8.4/...` URL - is scoped to the branch the agent is generating for.
- **The freshest facts postdate the model.** The corpus is re-ingested daily, so post-cutoff releases (e.g. Percona ClusterSync for MongoDB 0.8.1, the PXC Clone-plugin SST method) are present. A model with no web cannot know these at all.

**The honest boundary:** this is not pitched against a human in a browser. A person using a strong model *with* web search can usually reach the same public docs - for "how do I configure X," percona-dk ties that experience (cited inline, less drift) rather than beating it. The win is the *agent* loop: no web, executable output, version-sensitive, high cost of confidently wrong. It is largest for agents with no web access and for smaller tool-calling models that carry more stale defaults.

### What an agent gets wrong without it

Two kinds of failure, each verified against the live corpus:

- **🔵** the model, with no web, is actually *wrong*; percona-dk corrects it.
- **🟡** percona-dk is the authoritative, version-correct cite; a web-enabled chat could also get there.

| | The agent's answer with no web | What's actually true (verified in the corpus) |
|---|---|---|
| 🔵 | "PXC has no Clone-plugin SST method." | It does. [Clone SST](https://docs.percona.com/percona-xtradb-cluster/8.4/clone-sst/) shipped in PXC 8.4.4-4 ([PXC-4469](https://perconadev.atlassian.net/browse/PXC-4469), 2025-04-16), and is a tech-preview in 8.0 where `clone` has been in the default `wsrep_sst_allowed_methods` since 8.0.41. |
| 🔵 | "Use MongoDB's `mongosync`; Percona has no dedicated migration tool." | It does. [Percona ClusterSync for MongoDB](https://docs.percona.com/percona-clustersync-for-mongodb/) (PCSM, formerly Percona Link, v0.8.1) does change-stream replication for minimal-downtime Atlas-to-PSMDB migration. Truly *zero* downtime is limited because Atlas hides its backend nodes, so plan for minimal. |
| 🟡 | Emits long-removed flags: `innobackupex`, `--compress=quicklz`, `innodb_track_changed_pages`. | Removed in XtraBackup 8.0, in 8.0.34-29 (ZSTD is now the default), and in PS 8.0.30. Use the `xtrabackup` binary, ZSTD, and `--page-tracking`. A strong model often knows this; a weaker one does not. |
| 🟡 | Writes `innodb_log_file_size` into a PS 8.4 `my.cnf`. | Removed in 8.4, where `innodb_redo_log_capacity` is the only knob. `search_percona_docs(query, version="8.4")` returns only 8.4-tagged chunks, so the generated config matches the target. |
| 🟡 | Guesses at operator Custom Resource field names. | The corpus carries each operator's [CR options reference](https://docs.percona.com/percona-operator-for-mongodb/operator.html), so a `PerconaServerMongoDB` (or PXC/PG) manifest cites real fields. |

**Verify in 60 seconds:** ask any of these with **web search off** (the real condition inside most coding agents), first with the connector off, then on. Watch for the removed flag, the wrong-branch config key, or the Percona-specific tool the agent never reaches for.

## Who it's for

percona-dk pays off in proportion to two things: **how little web access the agent has, and how directly its output hits real infrastructure.** Sorted by how strong the win is:

| Persona | When it bites | Without percona-dk | With it | Honest condition |
|---|---|---|---|---|
| **Platform / DevOps engineer** generating Terraform, Ansible, Helm, or operator CRs with a coding agent | "Write the `PerconaServerMongoDB` CR with scheduled backups + PITR"; "generate the `my.cnf` for PS 8.4" | A renamed CR field, a removed flag, or `innodb_log_file_size` on 8.4 - applies cleanly, fails later | The agent looks the field up `version`-scoped mid-generation; the artifact cites real, current values | **strongest** - IDE/CI agents rarely have web, and the output is executable |
| **SRE / on-call** running a headless or autonomous ops agent | A remediation runbook drafted with no human reviewing each line | A confidently-wrong recovery step (wrong SST method, deprecated bootstrap flag) | The freshest version-correct procedure, cited - the agent has no other source | no web, no human, highest cost of wrong |
| **App developer (not a DBA)** using Cursor/Copilot to stand up Percona | "Back up this 300 GB Percona MySQL"; "migrate our Atlas Mongo to self-hosted" | Reaches for `mysqldump` / `mongosync`, misses XtraBackup / Percona ClusterSync | Surfaces the Percona-native tool the dev didn't know to ask for | depends whether their agent has web |
| **Smaller / local models** (Llama, Qwen via Ollama; air-gapped) | Any Percona question | More stale defaults and version blur than a frontier model | Connector + skill correct what the model can't | the gap is widest here |
| **Agent builders / ISVs** embedding percona-dk in their own product | They need Percona knowledge as a dependency, not a thing to build | Hand-maintain a fact base, or accept hallucinations | One endpoint = a maintained, daily-fresh Percona knowledge layer | they ship to their own no-web agents |

The honest non-target: **a person in a chat with web search asking "how do I configure X."** A strong model gets there on its own; percona-dk ties it (cited, less drift) rather than beating it. Build for the agents that *can't go look* - that's where it's real.

## Skills, the knowledge MCP, and why percona-dk has both

Two layers, different jobs:

- **A skill** is a static briefing the agent loads into context - *what to recommend and what to avoid* ("use XtraBackup, not `mysqldump`"; "Percona Server is not PXC"). Zero infrastructure, always present. But it's a snapshot a human wrote: it **goes stale**, it can't carry a 16,000-thread forum, and it can't hand a no-web agent a fact that postdates the model.
- **The knowledge MCP** (this project) is live retrieval of the *actual current text* - version-tagged, re-ingested daily, docs + blog + forum. It's the only layer that can give an offline agent a release that shipped after its training cutoff.

You want both: the skill tells the agent *what to say first and when to look something up*; percona-dk tells it *what's actually true on this version, right now*. The companion [Percona skills](https://github.com/Percona-Lab/skills) pair with this server for exactly that.

This split is a deliberate design choice. percona-dk is the **documentation/knowledge MCP** - live, version-scoped retrieval of the official Percona corpus, distinct from an MCP that queries a live database - and it has shipped since March 2026. It pairs with the [companion Percona skills](https://github.com/Percona-Lab/skills) for the "what to recommend" half. The trade-off is honest - if your agents mostly have web access, static skills plus doc links go a long way; the knowledge MCP earns its keep specifically for the no-web, version-sensitive, executable-output loop described above.

## Supported tools

percona-dk works with any AI tool that supports MCP or HTTP APIs:

| Tool | How it connects | Windows |
| --- | --- | --- |
| **Claude Desktop** | MCP server (stdio) - add to `claude_desktop_config.json` | Yes |
| **Claude Code** | MCP server (stdio) - add to `.claude/settings.json` | Yes |
| **Cursor** | MCP server (stdio) - add to `.cursor/mcp.json` | Yes |
| **Windsurf** | MCP server (stdio) - add to Windsurf MCP settings | Yes |
| **GitHub Copilot** | MCP server (stdio) - add to `.vscode/mcp.json`, use Agent Mode | Yes |
| **OpenAI Codex CLI** | MCP server (stdio) - add to `~/.codex/config.toml` | WSL only |
| **Codex IDE extension** | MCP server (stdio) - shares config with Codex CLI | Yes (VS Code) |
| **Cherry Studio** | MCP server (stdio) - add to MCP settings | Yes |
| **LM Studio** | MCP server (stdio) - configure in MCP client settings | Yes |
| **AnythingLLM** | MCP server (stdio) - edit `anythingllm_mcp_servers.json` | Yes |
| **Open WebUI** | REST API - point to `http://localhost:8000` | Yes |
| **LibreChat** | REST API or MCP via proxy - configure in YAML | Yes |
| **Any MCP client** | MCP server (stdio) | - |
| **Any HTTP client** | REST API on port 8000 | - |

> **Windows note:** percona-dk itself runs on Windows natively (Python + pip install). For the Codex CLI specifically, OpenAI recommends running inside WSL, though the Codex IDE extension in VS Code works natively. All other tools listed above work on Windows without WSL.

> **LLM compatibility:** MCP is a protocol, not a model feature. Any LLM with tool/function-calling support works, including Claude, GPT-4o, Gemini, Qwen, Llama (via Ollama), Mistral, and others. Reasoning-only models without tool-calling support are not compatible.

## Quick start

**macOS / Linux:**
```bash
curl -fsSL https://raw.githubusercontent.com/Percona-Lab/percona-dk/main/install-percona-dk | bash
```

**Windows** (PowerShell):
```powershell
irm https://raw.githubusercontent.com/Percona-Lab/percona-dk/main/install-percona-dk.ps1 | iex
```

This is a **full local install** - it clones the Percona doc repos, builds a local ChromaDB index, and runs a local MCP server against it. Everything stays on your machine; it works completely offline once indexed. First-run takes minutes to hours depending on how many sources you select.

The installer handles everything:

- Installs `uv` if needed (downloads Python 3.12 automatically - no system Python required)
- Clones the repo to `~/percona-dk` and creates an isolated virtual environment
- Auto-configures Claude Desktop, Claude Code, Cursor, and Windsurf
- Walks you through which doc repos to index, runs initial ingestion, sets up auto-refresh

Safe to re-run - detects existing installs and preserves your config.

> **Want one shared instance for a team instead of a copy per machine?** Run the server once over HTTP and point every client at a URL - see [Run as a streamable HTTP MCP server (beta)](#run-as-a-streamable-http-mcp-server-beta) below.

## What it does

```
Percona doc repos (GitHub)
        │
        ▼
  ┌─────────────┐
  │  Ingestion   │  Clone repos → parse Markdown/RST → chunk by heading → embed locally
  └──────┬──────┘
         ▼
  ┌─────────────┐
  │  ChromaDB    │  Local vector store (all-MiniLM-L6-v2 embeddings)
  └──────┬──────┘
         │
    ┌────┴────┐
    ▼         ▼
┌───────┐ ┌───────┐
│  API  │ │  MCP  │
│Server │ │Server │
└───────┘ └───────┘
```

- **Ingestion pipeline** - clones Percona doc repos, parses Markdown and reStructuredText sections, embeds locally (no API keys needed)
- **REST API** - `POST /search`, `GET /search` (Markdown, for agents), `GET /document/{repo}/{path}`, `GET /document?url=...`, `POST /feedback`, `GET /health`, `GET /stats`
- **MCP server** - `search_percona_docs`, `get_percona_doc` and `give_feedback` tools for any MCP-compatible client (see [MCP tools](#mcp-tools))

## MCP tools

| Tool | What it does |
|------|--------------|
| `search_percona_docs(query, top_k=5, version=None)` | Semantic search. Returns ranked Markdown snippets, each with its repo, file path, version, section and page URL. Pass `version` (for example `"8.4"`) to scope results to one release; version-agnostic content (community, single-branch repos) still comes back. |
| `get_percona_doc(repo=None, path=None, version=None, url=None, max_chars=30000, offset=0)` | Full Markdown of one page. Identify the page by `url` **or** by `repo` + `path` (+ `version` for multi-version repos). |
| `give_feedback(message, category, context=None, severity=None, tool_name=None)` | Lets an agent report a doc or tool problem it ran into. |

**Fetching a page by URL.** `get_percona_doc(url=...)` takes a page URL exactly as a search result prints it (`docs.percona.com`, `percona.community` or `forums.percona.com`) and resolves the repo, path and version from the index, so an 8.4 URL always returns the 8.4 file. Browser variants also resolve: `http://`, a `#anchor` or `?query`, the trailing-slash form instead of `.html`, and a forum topic link without the post number. `repo` / `path` / `version` keep working as before.

**Paging large pages.** Some pages are very large (the Percona Toolkit pages run to 150k+ characters). `get_percona_doc` returns at most `max_chars` characters per call (default 30000), cut at a line break. A truncated page ends with a line like:

```
[Truncated: showing characters 0-29921 of 150077. To read the next page, call get_percona_doc again with the same arguments and offset=29921.]
```

Call again with that `offset` for the next page. Pass a larger `max_chars` to get more in one call.

**Agent feedback.** `give_feedback` tells agents to report, without asking the user first, when a doc is wrong, missing, contradictory or outdated, when a product behaves differently from its docs, or when a percona-dk tool misbehaves. `category` is one of `documentation`, `product`, `mcp_server` or `other`; `severity` is optional (`high`, `medium`, `low`). The description also tells agents never to include secrets or private data (passwords, keys, tokens, hostnames, customer names, the user's own config). Secrets that slip through are scrubbed (see [Usage metrics and retention](#usage-metrics-and-retention)) and entries expire after 90 days. Each submission is appended as one JSON line, with a UTC timestamp and a short id, to `$DATA_DIR/feedback.jsonl` on the machine running the MCP server (for the remote shim, that is the shared instance). Nothing is sent anywhere else. Review it with:

```bash
tail -n 20 ~/percona-dk/data/feedback.jsonl | jq .
```

**Remote shim.** Internal users who connect through `percona-dk-mcp-remote` (a local stdio MCP that forwards to the shared instance's REST API, see `src/percona_dk/mcp_remote_shim.py`) get the same three tools with the same arguments: `get_percona_doc` calls `GET /document` (by URL or by repo and path, with `max_chars` and `offset`) and `give_feedback` calls `POST /feedback`. Off VPN, every tool returns a "VPN required" message instead of failing.

## Content sources

percona-dk indexes three kinds of content into a single searchable corpus:

| Source | What it covers | Refresh |
|---|---|---|
| **Official docs** (GitHub) | 22 Percona product doc repos across 7 stacks | Incremental, daily |
| **Community blog** (percona.community/blog) | ~280 long-form posts: deep dives, tuning walkthroughs, release overviews | Daily, via sitemap `lastmod` |
| **Percona forums** (forums.percona.com) | ~16,000 Discourse topics: real-world Q&A, troubleshooting threads, configuration discussions | Daily, via sitemap `lastmod` |

Blog and forum ingestion can be toggled independently in `.env` (`INGEST_BLOG=true`, `INGEST_FORUM=true`). For existing installs, re-run `percona-dk-ingest` after pulling the latest release to pick them up.

## Available repos

The installer lets you choose which stacks to index. All repos are public Percona GitHub repositories.

| Stack | Repo | Product |
|-------|------|---------|
| **MySQL** | `percona/psmysql-docs` | Percona Server for MySQL |
| **MySQL** | `percona/pxc-docs` | Percona XtraDB Cluster |
| **MySQL** | `percona/pxb-docs` | Percona XtraBackup |
| **MySQL** | `percona/pdmysql-docs` | Percona Distribution for MySQL |
| **MySQL** | `percona/ps-binlog-server-docs` | Percona Binlog Server |
| **MongoDB** | `percona/psmdb-docs` | Percona Server for MongoDB |
| **MongoDB** | `percona/pbm-docs` | Percona Backup for MongoDB |
| **MongoDB** | `percona/pcsm-docs` | Percona ClusterSync for MongoDB |
| **PostgreSQL** | `percona/postgresql-docs` | Percona Distribution for PostgreSQL |
| **PostgreSQL** | `percona/pg_tde` | pg_tde (Transparent Data Encryption) |
| **PostgreSQL** | `percona/pgsm-docs` | pg_stat_monitor |
| **Valkey** | `percona/percona-valkey-doc` | Percona Packages for Valkey |
| **Kubernetes Operators** | `percona/k8sps-docs` | Operator for MySQL |
| **Kubernetes Operators** | `percona/k8spxc-docs` | Operator for PXC |
| **Kubernetes Operators** | `percona/k8spsmdb-docs` | Operator for MongoDB |
| **Kubernetes Operators** | `percona/k8spg-docs` | Operator for PostgreSQL |
| **OpenEverest** | `openeverest/everest-doc` | OpenEverest DBaaS Platform |
| **Tools and PMM** | `percona/pmm` | Percona Monitoring and Management (PMM 3) |
| **Tools and PMM** | `percona/pmm_dump_docs` | PMM Dump |
| **Tools and PMM** | `percona/proxysql-admin-tool-doc` | ProxySQL Admin Tool |
| **Tools and PMM** | `percona/percona-toolkit` | Percona Toolkit (RST docs) |
| **Tools and PMM** | `percona/repo-config-docs` | Percona Software Repositories |

The MySQL stack and Tools are indexed by default. MongoDB, PostgreSQL, Kubernetes Operators, and OpenEverest are opt-in during installation.

### Adding repos after installation

Re-run the installer - it will show your current selection with existing repos pre-ticked, detect the change, and prompt you to re-index:

```bash
curl -fsSL https://raw.githubusercontent.com/Percona-Lab/percona-dk/main/install-percona-dk | bash
```

Or edit `.env` directly and re-run ingestion:

```bash
# Edit ~/percona-dk/.env, then:
DOTENV_PATH=~/percona-dk/.env ~/percona-dk/.venv/bin/percona-dk-ingest
```

## Manual MCP configuration

If you need to configure an MCP client manually, use:

```json
{
  "mcpServers": {
    "percona-dk": {
      "command": "/path/to/percona-dk/.venv/bin/python",
      "args": ["-m", "percona_dk.mcp_server"],
      "env": { "DOTENV_PATH": "/path/to/percona-dk/.env" }
    }
  }
}
```

For Claude Desktop: `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or `~/.config/Claude/claude_desktop_config.json` (Linux).

For Claude Code: `~/.claude/settings.json`.

For GitHub Copilot (VS Code), add to `.vscode/mcp.json`:

```json
{
  "servers": {
    "percona-dk": {
      "command": "/path/to/percona-dk/.venv/bin/percona-dk-mcp"
    }
  }
}
```

Then switch to **Agent Mode** in Copilot Chat to use MCP tools.

For OpenAI Codex CLI, add to `~/.codex/config.toml`:

```toml
[mcp_servers.percona-dk]
command = ["/path/to/percona-dk/.venv/bin/percona-dk-mcp"]
```

## Run as a streamable HTTP MCP server (beta)

By default the MCP server runs over **stdio**, which means each AI tool spawns its own local subprocess. That's the simplest setup and what the installer wires up. If you'd rather run percona-dk **once** as a long-running HTTP service -- so multiple clients (or remote clients, or clients that prefer URL-based connectors) can all hit the same instance -- the server also supports two HTTP transports:

- **`streamable-http`** -- the current MCP HTTP transport. Recommended for new clients.
- **`sse`** -- the older Server-Sent Events transport. Still supported for clients that haven't moved to streamable-http yet.

Both are marked beta because the upstream MCP HTTP transports are still evolving and not every client implements them the same way. The stdio path is the stable default.

Start the server in HTTP mode:

```bash
# Streamable HTTP (recommended)
~/percona-dk/.venv/bin/percona-dk-mcp --transport streamable-http --host 0.0.0.0 --port 8402

# SSE (for older clients)
~/percona-dk/.venv/bin/percona-dk-mcp --transport sse --host 0.0.0.0 --port 8402
```

The endpoint is `http://your-host:8402/mcp` for streamable-http, or `http://your-host:8402/sse` for SSE.

### Where it works (and where it won't) -- read this before you pick a URL

**Which URL is reachable depends on *who* connects to it.** There are two connection models, and the difference matters:

- **Clients that connect from your own machine** -- Cursor, Windsurf, Zed, Continue, Cline, and the `mcp-remote` bridge (below). These reach whatever address *your machine* can reach: `localhost`, a LAN/private IP, a VPN address, or a public URL all work.
- **Native "add a custom connector by URL" in Claude Desktop / claude.ai** -- these do **not** connect from your machine. They proxy the MCP traffic through Anthropic's servers, so the endpoint has to be reachable **from the public internet** -- a publicly resolvable HTTPS URL (ideally with auth and TLS). A `localhost` or LAN-only address will appear to add but every tool call will fail, because Anthropic's cloud can't reach your laptop.

So:

| You're hosting on... | Cursor / Windsurf / `mcp-remote` (connect from your machine) | Claude Desktop / claude.ai native custom connector (proxied through Anthropic) |
|---|---|---|
| `localhost` / LAN / private IP | ✅ works | ❌ won't reach it |
| VPN-only address | ✅ works (if you're on the VPN) | ❌ won't reach it |
| Public HTTPS URL | ✅ works | ✅ works |

**For Claude Desktop / Claude Code against a `localhost` or LAN instance, use the `mcp-remote` bridge** -- it runs on your machine, connects locally, and exposes the server to Claude over stdio, sidestepping the public-reachability requirement entirely:

```json
{
  "mcpServers": {
    "percona-dk": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://your-host:8402/mcp"]
    }
  }
}
```

Only reach for a *native* URL custom connector when the instance is already on a public HTTPS URL.

Use cases this unlocks:

- **One shared instance for a team** -- index once on a server, let everyone's IDE hit the same corpus instead of each engineer running a local copy. On a LAN/private network, every client connects directly; expose it publicly only if you also need native Claude custom connectors.
- **Lightweight clients** -- machines that don't have Python or `uv` installed can still use percona-dk by pointing at a remote URL.
- **Custom connectors** -- any client that adds an MCP server by URL can connect, subject to the reachability rules above (direct-connect clients work on any address they can reach; native Claude connectors need a public URL).

If you just want the default single-user experience, stick with the stdio install from the Quick Start -- no flags needed.

## Running as a public endpoint

These settings matter when the HTTP MCP server or the REST API is reachable by anyone. Local stdio use is unaffected: calls with no HTTP request are never rate-limited.

| Variable | Default | Meaning |
|---|---|---|
| `DK_HASH_SECRET` | random per process | HMAC secret for the per-day client-IP hash used as a rate-limit key. The hash is pseudonymous: anyone with the secret can recompute it for a known IP. |
| `DK_MAX_CONCURRENT` | `4` | Searches that may run at once. A search that finds no free slot gets "busy" (REST: 429 with `Retry-After`). |
| `DK_SEARCH_TIMEOUT_S` | `10` | Seconds a caller waits for a search (REST: 504 after that). |
| `DK_CLIENT_RATE_PER_MIN` | `120` | Search and document calls per client per minute (REST: 429 with `Retry-After`). Feedback is fixed at 5 per client per hour. |
| `DK_TRUST_PROXY_HEADERS` | off | `1`/`true`/`yes`/`on`: take the client IP from `CF-Connecting-IP`, else the right-most `X-Forwarded-For` entry. Off: use the socket peer address only. |

- **Limits and the search pool are per process.** Run one worker; N workers means N times every limit.
- **Set `DK_HASH_SECRET`.** Without it the hashes change on every restart and differ between processes.
- **Set `DK_TRUST_PROXY_HEADERS=1` only when the origin is reachable solely through your proxy** (for example Cloudflare, then nginx). Otherwise any client can send a forged header and pick its own rate-limit key. nginx must set the headers itself from the verified address, not pass the client's on:

  ```nginx
  set_real_ip_from <each Cloudflare IP range>;
  real_ip_header CF-Connecting-IP;

  location /mcp {
      proxy_set_header CF-Connecting-IP $remote_addr;
      proxy_set_header X-Forwarded-For $remote_addr;
      # Streamable HTTP keeps long-lived streamed responses open:
      # no buffering, HTTP/1.1 to the upstream, and a long read timeout.
      proxy_http_version 1.1;
      proxy_buffering off;
      proxy_read_timeout 3600s;
      proxy_pass http://127.0.0.1:8402;
  }
  ```

- **Bind to loopback behind the proxy:** `percona-dk-mcp --transport streamable-http --host 127.0.0.1 --port 8402`, `percona-dk-server --host 127.0.0.1 --port 8000`.
- **Logs.** percona-dk turns off uvicorn access logs and logs only query lengths and truncated IPs. nginx's default `access_log` still records `GET /search?q=...` and full client IPs: use a `log_format` without `$args`, `$request_uri` or `$request` (use `$uri`) and without full `$remote_addr`, or turn the access log off. If you start the apps with the `uvicorn` CLI instead of the entry points, pass `--no-access-log`.

### Usage metrics and retention

Each call that passes the rate limit adds one row to `$DATA_DIR/metrics.db` (SQLite): the tool, the client's self-reported name (MCP `clientInfo`, or `rest`), result count, top score, latency, CPU time, query length, top repo, and a client id. The client id is a keyed hash (`DK_HASH_SECRET`) of the ISO week and the truncated IP (/24 IPv4, /48 IPv6), so repeat use within a week can be counted while no full IP is stored and clients can't be linked across weeks. Raw query text goes only to a separate `queries` table. `metrics.db` is created with mode 0600. Client names that aren't short plain text are stored as `other`.

| Data | Kept |
|---|---|
| Query text (`metrics.db`, `queries`) | 30 days |
| Usage events (`metrics.db`, `events`) | 400 days |
| Feedback (`feedback.jsonl`) | 90 days |

The HTTP servers purge expired rows once a day; `percona-dk-report` also purges after printing. Feedback `message`, `context` and `tool_name` are scrubbed of secret assignments (names ending in password, passwd, pwd, secret, token, api key or access key, optionally followed by `_key`, `_id`, `_hash` or `_value`, as `NAME=value`, `NAME: value` or JSON), Bearer and Basic credentials, AWS key ids, URI credentials, PEM blocks and IPv4 addresses, then clipped to 2,000 characters (100 for `tool_name`). Appends and purges of `feedback.jsonl` take a file lock, so the MCP and REST servers can share one `DATA_DIR`.

Weekly report (Markdown, or `--json`). Calls with no client id (stdio, or no IP) are counted separately and left out of unique clients and repeat rate. Client ids rotate each ISO week, so over more than 7 days a client counts once per week seen. Behind a proxy, set `DK_TRUST_PROXY_HEADERS=1`, or every user shares the proxy's id. The report shows unique clients, repeat rate, client mix, calls per tool, zero-result and low-score (top score < 0.35) search rates, top repos and CPU seconds.

```bash
percona-dk-report --days 7
percona-dk-report --days 30 --json
```

## Search tuning

Search defaults can be overridden in `.env`:

| Variable | Default | Meaning |
|---|---|---|
| `HYBRID` | on | Dense vectors plus FTS5 keyword search, fused with RRF. `0`/`false`/`no`/`off` turns it off; `1`/`true`/`yes`/`on` keeps it on; any other value keeps it on and logs a warning. Only runs when the keyword index exists, otherwise search is dense-only. |
| `COMMUNITY_PENALTY` | `0.08` | Rank penalty applied to forum and blog hits against docs when searching all sources. |
| `COMMUNITY_RRF_WEIGHT` | `0.7` | Factor on community lists in the hybrid fusion. |
| `RERANKER` | `none` | Optional fastembed cross-encoder (needs the `quality` extra). |

On the 100-question golden set over the full 82k-chunk index, recall@3 went from 0.49 (dense only, penalty 0.05) to 0.62 (hybrid, penalty 0.08) at p95 ~1.6 s. The reranker stays off by default: p95 reached 5.3 s and it lowered recall on top of hybrid. Trade-off: the golden set scores docs pages only, so forum and blog hits are under-valued; community still appears in the top 10 for 75 of 100 questions.

## Keeping docs up to date

The MCP server **automatically syncs** docs in the background. On each startup, it checks when the last sync ran. If it's been more than 7 days (configurable), it pulls the latest from GitHub and re-embeds only the files that changed - all in the background so the server starts immediately. Existing data stays searchable during the sync.

Configure the refresh interval in `.env`:

```bash
REFRESH_DAYS=7   # check every 7 days (default)
REFRESH_DAYS=1   # check daily
REFRESH_DAYS=0   # disable auto-refresh
```

You can also refresh manually at any time:

```bash
DOTENV_PATH=~/percona-dk/.env ~/percona-dk/.venv/bin/percona-dk-ingest
```

## REST API

```bash
# Start the API server
~/percona-dk/.venv/bin/percona-dk-server
# Open http://localhost:8000/docs for Swagger UI
```

```bash
curl -X POST http://localhost:8000/search \
  -H "Content-Type: application/json" \
  -d '{"query": "How to configure PMM for MySQL monitoring", "top_k": 5}'
```

### GET /search (for agents without a connector)

An agent's web-fetch tool can usually only send GET, so `POST /search` is out of reach unless an MCP connector is configured. `GET /search` takes the same search as query parameters and returns `text/markdown` in exactly the layout `search_percona_docs` uses:

| Parameter | Meaning |
|-----------|---------|
| `q` | Search query (required) |
| `version` | Optional version scope, for example `8.4` (same behavior as the MCP tool) |
| `top_k` | Number of results, default 5, clamped to 1-20 |

```bash
curl 'http://localhost:8000/search?q=pxc+bootstrap+first+node&version=8.4&top_k=3'
```

An agent can then open any result's URL directly, or read the full page through `GET /document?url=...` with that URL, or through `GET /document/{repo}/{path}?version=X`, using the repo's short name (the part after `percona/`, for example `pxb-docs`) and the path the result prints.

### GET /document

Returns one page as JSON: `repo`, `version`, `path`, `content`, plus `offset` and `total_chars`. Identify the page either way:

```bash
# By the URL a search result prints; repo, path and version come from the index
curl -G 'http://localhost:8000/document' \
  --data-urlencode 'url=https://docs.percona.com/percona-xtrabackup/8.4/backup-overview.html'

# By repo and path (version required for multi-version repos, else 409)
curl 'http://localhost:8000/document/pxb-docs/docs/backup-overview.md?version=8.4'
```

Both forms take `max_chars` (default 30000) and `offset` and page large documents exactly like `get_percona_doc`: a cut page ends with a line giving the `offset` of the next one. An `offset` past the end returns 400; a URL that matches no indexed page returns 404.

### POST /feedback

Records a problem report in `$DATA_DIR/feedback.jsonl`, in the same format as the `give_feedback` tool. The body takes the same fields; `message` and `category` are required:

```bash
curl -X POST http://localhost:8000/feedback \
  -H "Content-Type: application/json" \
  -d '{"message": "innodb_log_file_size page is outdated for 8.4", "category": "documentation", "severity": "high"}'
```

The response is `{"id": "...", "category": "..."}`.

## How it works

1. **Ingestion** (`percona-dk-ingest`): Shallow-clones each doc repo, walks all `.md` and `.rst` files, splits them at h2/h3 heading boundaries into chunks of ~500-800 tokens each. Metadata includes source repo, file path, heading hierarchy, and a constructed `docs.percona.com` URL.

2. **Embedding**: ChromaDB's built-in `all-MiniLM-L6-v2` model generates 384-dimensional embeddings locally. No external API calls.

3. **Search**: Queries are embedded with the same model and matched against the corpus using cosine similarity. Results include the original Markdown text, source metadata, and relevance scores.

4. **Repo suggestions**: If a search returns weak results and the query matches keywords from a repo that isn't indexed, the MCP server suggests adding that repo.

## Project structure

```
percona-dk/
├── src/percona_dk/
│   ├── ingest.py          # Ingestion pipeline
│   ├── server.py          # FastAPI REST server
│   ├── mcp_server.py      # MCP server for AI tools
│   ├── shared.py          # Search formatting, URL resolution, paging (used by both servers)
│   ├── repo_registry.py   # Known repos + suggestion logic
│   └── version_check.py   # Update notifications
├── install-percona-dk     # One-line installer
├── pyproject.toml
└── .env.example
```

## Future direction

Potential next steps:

- **Deeper agent affordances** -- structured/typed results, "is X supported in version Y" as a first-class answer, and empty-result guidance that tells the agent what to try next, as AI-generated install scripts, playbooks, and CRs become standard workflow
- **Better embeddings** - swap in a larger model for improved search quality
- **Source-type filtering** - let clients restrict searches to docs-only, community-only, or weight them differently
- **Additional sources** - knowledge base articles, release notes archives, conference talk transcripts
- **Hosted service** - centrally hosted API for team-wide or customer access

## License

Apache 2.0
