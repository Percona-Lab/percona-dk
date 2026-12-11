# Search-quality evaluation

`eval/golden.jsonl` is a set of 100 natural questions, each with the docs.percona.com
page(s) that answer it. `python -m percona_dk.eval` runs them against a search
backend and reports how often the right page shows up.

## Run

```bash
# percona-dk REST (POST /search)
python -m percona_dk.eval --golden eval/golden.jsonl --rest http://localhost:8000

# any MCP server with a search tool (defaults match percona-dk)
python -m percona_dk.eval --golden eval/golden.jsonl --mcp https://host/mcp \
    [--tool search_percona_docs] [--query-arg query] [--header 'Authorization:Bearer TOKEN']

# only the repos a small local index contains
python -m percona_dk.eval --golden eval/golden.jsonl --rest http://localhost:8000 \
    --only-repos percona/psmysql-docs,percona/pxb-docs,percona/pmm

# save the full report (metrics plus the URLs returned for every question)
... --out /path/to/report.json

# check that every expected URL still returns 200 on docs.percona.com (no backend needed)
python -m percona_dk.eval --golden eval/golden.jsonl --check-urls
```

Requests are sent one at a time. Keep it that way against shared servers.

## Metrics

- **recall@3 / recall@10**: share of questions where an expected page is in the top 3 / top 10.
- **MRR**: mean of 1 / rank of the first expected page (0 when missing).
- **wrong-version rate**: among questions with a `version`, the share whose top 3 contains a
  result tagged with a different version.
- **community top-3 share**: share of top-3 results from `percona-forums` or
  `percona-community-blog`, over questions that are not `kind: error`.
- **p50 / p95**: client-side latency in seconds (nearest rank).
- **by repo**: recall@3 per `repo`.

A result matches when its URL path equals an expected path. Scheme and host are ignored,
as are `.html` / `.md` / no suffix and `/` versus `/index.html`. A `/latest/` URL never
matches a versioned expected path.

## Search defaults

The backend defaults come from this golden set: `HYBRID` on, `COMMUNITY_PENALTY=0.08`,
`COMMUNITY_RRF_WEIGHT=0.7`, `RERANKER=none`. Set `HYBRID=0` for dense-only runs.
On the 100-question golden set over the full 82k-chunk index, recall@3 went from 0.49 (dense only, penalty 0.05) to 0.62 (hybrid, penalty 0.08) at p95 ~1.6 s. The reranker stays off by default: p95 reached 5.3 s and it lowered recall on top of hybrid. Trade-off: the golden set scores docs pages only, so forum and blog hits are under-valued; community still appears in the top 10 for 75 of 100 questions.

## Row format

One JSON object per line:

```json
{"id": "pxb-84-incremental", "query": "How can I take an incremental backup of MySQL with xtrabackup?",
 "version": "8.4", "repo": "percona/pxb-docs", "kind": "howto",
 "expected": ["/percona-xtrabackup/8.4/create-incremental-backup.html"]}
```

| field | meaning |
|---|---|
| `id` | unique, `<product>-<version>-<topic>` |
| `query` | the question as a DBA or an agent would type it |
| `version` | version filter sent to the backend, or `null` for unversioned products |
| `repo` | indexed source repo the answer lives in (`percona/pxb-docs`, ...) |
| `kind` | `howto`, `reference`, `error`, `option` or `release` |
| `expected` | URL paths on docs.percona.com; any one counts. Include the versioned path when the site is versioned |

Some operator and PBM pages are reachable under several URL forms (`/latest/`, a concrete
release, or the form the indexer emits, which redirects). List every form that may be returned.

## Add a row

1. Find the page in the product's own `llms.txt` (for example
   `https://docs.percona.com/percona-xtrabackup/8.4/llms.txt`). The product list is at
   `https://docs.percona.com/llms.txt`.
2. Read the page and confirm it answers the question. For `error` and `option` rows the exact
   string (error code, `--option`, system variable) must appear on the page.
3. Write the question naturally. Do not paste the page title.
4. Append the row, then run `--check-urls`; it must exit 0.

Keep the mix: error and option rows should stay above a quarter of the set, and versioned
rows should stay above 40%.
