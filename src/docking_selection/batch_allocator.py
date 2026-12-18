"""Whole-batch scaffold accounting for F2 candidate selection."""
from collections import Counter
from dataclasses import replace

from docking_selection.selector import ALL_MODES, PortfolioSelector


class ReservedPortfolioSelector(PortfolioSelector):
    """Use the usual portfolio ranking, sharing the cap with earlier reserves."""

    def __init__(self, selector: PortfolioSelector, reserved_counts, *, scaffold_cap=None):
        super().__init__(
            fingerprint=selector.fingerprinter.spec,
            config=replace(
                selector.config, scaffold_cap_modes=ALL_MODES, epsilon=0.0,
                max_per_scaffold=scaffold_cap if scaffold_cap is not None else selector.config.max_per_scaffold,
            ),
            reference=selector.reference,
            dockability=selector.dockability,
        )
        self.reserved_counts = dict(reserved_counts)

    def _over_scaffold_cap(self, item, scaffold_counts):
        key = item.scaffold
        return super()._over_scaffold_cap(
            item, {key: scaffold_counts.get(key, 0) + self.reserved_counts.get(key, 0)}
        )


class ScaffoldLedger:
    def __init__(self, cap, scaffold, candidates):
        self.cap = cap
        self.scaffold = scaffold
        self.keys = {
            row["candidate_id"]: self.key(row["canonical_smiles"])
            for row in candidates
        }
        self.counts = Counter()
        self.rejected = Counter()
        self.requested = Counter()

    def key(self, smiles):
        if not smiles:
            return None
        try:
            return self.scaffold(smiles, generic=True)
        except (ValueError, RuntimeError):
            return None

    def admit(self, purpose, picks, *, scaffold_cap=None):
        """Account for each reserve through the same cap, preserving its order."""
        self.requested[purpose] += len(picks)
        accepted = []
        for pick in picks:
            key = self.keys[pick["candidate_id"]]
            if key and self.counts[key] >= (self.cap if scaffold_cap is None else scaffold_cap):
                self.rejected[purpose] += 1
                continue
            if key:
                self.counts[key] += 1
            accepted.append(pick)
        return accepted

    def is_escape(self, row, parents, incumbent_key):
        key = self.keys[row["candidate_id"]]
        anchors = {self.key(parent) for parent in parents} - {None, ""}
        if not anchors and incumbent_key:
            anchors.add(incumbent_key)
        return bool(key and anchors and key != incumbent_key and key not in anchors)

    def available_capacity(self, candidates):
        """Upper bound before similarity, quota, and dockability filters."""
        sizes = Counter(self.keys[row["candidate_id"]] for row in candidates)
        return sizes.pop(None, 0) + sizes.pop("", 0) + sum(
            min(size, max(0, self.cap - self.counts[key])) for key, size in sizes.items()
        )

    def escape(self, candidates, n, *, parents_for, incumbent, attempts, rank, ceiling,
               strong_pivot=False, eligible=None, novelty=None, max_scaffold_attempts=None):
        """Pick at most one untested or under-tested representative per scaffold."""
        incumbent_key = self.key(incumbent)
        tested = Counter(
            self.key(attempt.get("canonical_smiles"))
            for attempt in attempts
        )
        best_by_scaffold = {}
        routes = {}
        for row in candidates:
            cid = row["candidate_id"]
            key = self.keys[cid]
            if not key or key == incumbent_key or self.counts[key] >= self.cap:
                continue
            if max_scaffold_attempts is not None and tested[key] > max_scaffold_attempts:
                continue
            if not strong_pivot and not self.is_escape(row, parents_for(row), incumbent_key):
                continue
            score = rank(row)
            if score is None or (ceiling is not None and score > ceiling):
                continue
            if eligible is not None and not eligible(row["canonical_smiles"]):
                continue
            proposal = row.get("proposal") or {}
            is_hop = proposal.get("generation_source") == "scaffold_hop_retrieve"
            if strong_pivot:
                route = (proposal.get("hypothesis") or "").partition("|")[0]
                routes[cid] = "de_novo_scaffold" if route == "scaffold_redesign" else route
            candidate = (not is_hop if strong_pivot else False, score, cid)
            if key not in best_by_scaffold or candidate < best_by_scaffold[key]:
                best_by_scaffold[key] = candidate

        ranked = sorted(
            (fallback, 0 if strong_pivot else tested[key], score, cid, tested[key])
            for key, (fallback, score, cid) in best_by_scaffold.items()
        )
        if strong_pivot:
            first_by_route = {}
            for item in ranked:
                route = routes[item[3]]
                if route in {"de_novo_scaffold", "scaffold_hop_parent"}:
                    first_by_route.setdefault(route, item)
            first = set(first_by_route.values())
            ranked.sort(key=lambda item: (item[0], item not in first))
        if novelty is not None:
            from docking_selection.fingerprints import rank_normalize

            potency = rank_normalize([-item[2] for item in ranked])
            diversity = rank_normalize([novelty(item[3]) for item in ranked])
            ranked = [
                item for _, item in sorted(
                    zip((-(0.6 * p + 0.4 * d) for p, d in zip(potency, diversity)), ranked)
                )
            ]
        return [
            {
                "candidate_id": cid,
                "reason": (
                    f"scaffold_escape_reserve | predicted_objective={score:.3f}"
                    f" | prior_scaffold_attempts={effort}"
                ),
            }
            for _, _, score, cid, effort in ranked[:n]
        ]
