"""Scoring: recall@k, MRR, wrong-version rate, community share, latency."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from percona_dk.eval.golden import GoldenItem, url_matches

COMMUNITY_REPOS = {"percona-forums", "percona-community-blog"}


@dataclass(frozen=True)
class Hit:
    url: str
    version: str | None
    source_repo: str


@dataclass
class Report:
    n: int
    recall_at_3: float
    recall_at_10: float
    mrr: float
    wrong_version_rate: float
    community_top3_share: float
    p50_s: float
    p95_s: float
    by_repo: dict[str, float] = field(default_factory=dict)

    def to_json(self) -> dict:
        return asdict(self)

    def to_markdown(self) -> str:
        lines = [
            "| n | recall@3 | recall@10 | MRR | wrong-version | community top-3 | p50 s | p95 s |",
            "|---|---|---|---|---|---|---|---|",
            f"| {self.n} | {self.recall_at_3:.3f} | {self.recall_at_10:.3f} "
            f"| {self.mrr:.3f} | {self.wrong_version_rate:.3f} "
            f"| {self.community_top3_share:.3f} | {self.p50_s:.2f} | {self.p95_s:.2f} |",
            "",
            "| repo | recall@3 |",
            "|---|---|",
        ]
        lines += [f"| {r} | {v:.3f} |" for r, v in sorted(self.by_repo.items())]
        return "\n".join(lines)


def first_rank(item: GoldenItem, hits: list[Hit]) -> int | None:
    """1-based rank of the first hit matching any expected path."""
    for rank, hit in enumerate(hits, start=1):
        if any(url_matches(hit.url, e) for e in item.expected):
            return rank
    return None


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    t = sorted(values)
    return t[min(len(t) - 1, int(q * len(t)))]


def _ratio(num: float, den: float) -> float:
    return num / den if den else 0.0


def score(items: list[GoldenItem], runs: list[tuple[list[Hit], float]]) -> Report:
    if len(items) != len(runs):
        raise ValueError("items and runs differ in length")
    ranks = [first_rank(i, hits) for i, (hits, _) in zip(items, runs)]
    n = len(items)

    versioned = [(i, h[:3]) for i, (h, _) in zip(items, runs) if i.version]
    wrong = sum(
        any(x.version and x.version != i.version for x in top) for i, top in versioned
    )

    community = total = 0
    for i, (hits, _) in zip(items, runs):
        if i.kind == "error":
            continue
        top = hits[:3]
        total += len(top)
        community += sum(h.source_repo in COMMUNITY_REPOS for h in top)

    repo_hits: dict[str, list[bool]] = {}
    for item, rank in zip(items, ranks):
        repo_hits.setdefault(item.repo, []).append(rank is not None and rank <= 3)

    times = [t for _, t in runs]
    return Report(
        n=n,
        recall_at_3=_ratio(sum(r is not None and r <= 3 for r in ranks), n),
        recall_at_10=_ratio(sum(r is not None and r <= 10 for r in ranks), n),
        mrr=_ratio(sum(1 / r for r in ranks if r), n),
        wrong_version_rate=_ratio(wrong, len(versioned)),
        community_top3_share=_ratio(community, total),
        p50_s=_percentile(times, 0.5),
        p95_s=_percentile(times, 0.95),
        by_repo={r: _ratio(sum(v), len(v)) for r, v in repo_hits.items()},
    )
