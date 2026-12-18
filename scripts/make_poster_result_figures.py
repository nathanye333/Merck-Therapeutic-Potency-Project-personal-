"""Generate three poster Results figures (finding-ready PNGs)."""
from __future__ import annotations

import json
import math
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "scripts" / "outputs"
OUT.mkdir(parents=True, exist_ok=True)

# Shared top-N for Agentic vs DOCKSTRING paper boxes.
TOP_N = 30
MOLOPT_METHODS = ("graph_ga", "bo_gp_exact", "selfies_ga", "random_zinc", "bo_gp_exact_ei")

# Palette sampled from the Agentic Design workflow diagram.
NAVY = "#083058"  # arrows / dark text
TEAL = "#108098"  # teal box borders


def _style():
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.edgecolor": NAVY,
            "axes.labelcolor": NAVY,
            "xtick.color": NAVY,
            "ytick.color": NAVY,
            "text.color": NAVY,
            "figure.facecolor": "white",
            "axes.facecolor": "white",
            "savefig.facecolor": "white",
            "savefig.bbox": "tight",
            "savefig.dpi": 300,
        }
    )


def _mol_wt(smiles: str) -> float | None:
    try:
        from rdkit import Chem
        from rdkit.Chem import Descriptors
    except ImportError:
        return None
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    return float(Descriptors.MolWt(mol))


def _top_n(vals: list[float], n: int = TOP_N) -> list[float]:
    clean = [float(v) for v in vals if v is not None and math.isfinite(float(v))]
    return sorted(clean)[:n]


def _molopt_f2_docks_pooled(*, mw_max: float | None = 550.0) -> list[float]:
    """All molopt F2 docking scores pooled across methods."""
    docks: list[float] = []
    for method in MOLOPT_METHODS:
        base = ROOT / "official_results" / "molopt" / method / "F2"
        if not base.exists():
            continue
        for trial in sorted(base.glob("trial-*.json")):
            data = json.loads(trial.read_text(encoding="utf-8"))
            smiles = data.get("new_smiles") or []
            raw = data.get("raw_scores") or []
            scores = data.get("scores") or []
            n = max(len(smiles), len(raw), len(scores))
            for i in range(n):
                smi = smiles[i] if i < len(smiles) else None
                if mw_max is not None and smi:
                    mw = _mol_wt(smi)
                    if mw is None or mw > mw_max:
                        continue
                dock = None
                if i < len(raw) and isinstance(raw[i], dict) and raw[i].get("F2") is not None:
                    dock = float(raw[i]["F2"])
                elif i < len(scores):
                    s = scores[i]
                    if isinstance(s, dict) and s.get("F2") is not None:
                        dock = -float(s["F2"])
                    elif isinstance(s, (int, float)):
                        dock = -float(s)
                if dock is not None and math.isfinite(dock):
                    docks.append(dock)
    return docks


def _molopt_qedpen_objectives_pooled() -> list[float]:
    """All molopt QED-pen objectives f = F2 + 10(1-QED), pooled across methods."""
    objs: list[float] = []
    for method in MOLOPT_METHODS:
        base = ROOT / "official_results" / "molopt" / method / "F2_qed-pen-v3"
        if not base.exists():
            continue
        for trial in sorted(base.glob("trial-*.json")):
            data = json.loads(trial.read_text(encoding="utf-8"))
            raw = data.get("raw_scores") or []
            scores = data.get("scores") or []
            if raw and isinstance(raw[0], dict) and "F2" in raw[0] and "QED" in raw[0]:
                for s in raw:
                    f2 = s.get("F2")
                    qed = s.get("QED")
                    if f2 is None or qed is None:
                        continue
                    objs.append(float(f2) + 10.0 * (1.0 - float(qed)))
            else:
                for s in scores:
                    objs.append(-float(s))
    return objs


def _agentic_f2_top() -> list[float]:
    """Pool unique agentic F2 docks so top-30 is available."""
    by_key: dict[str, float] = {}

    def _add(key: str, score: float) -> None:
        if key in by_key:
            by_key[key] = min(by_key[key], score)
        else:
            by_key[key] = score

    for m in json.loads((ROOT / "configs" / "top_molecules_qed.json").read_text(encoding="utf-8"))[
        "molecules"
    ]:
        key = str(m.get("inchikey") or m.get("smiles"))
        _add(key, float(m["docking_score"]))

    for m in json.loads((ROOT / "data" / "f2_global_backtrack.json").read_text(encoding="utf-8"))[
        "members"
    ]:
        key = str(m.get("candidate_id") or m.get("smiles"))
        _add(key, float(m["score"]))

    return _top_n(list(by_key.values()))


def _agentic_qedpen_top() -> list[float]:
    elites = json.loads((ROOT / "configs" / "seeds-f2-qed-pen.json").read_text(encoding="utf-8"))["roles"][
        "elite"
    ]
    seen: set[str] = set()
    vals: list[float] = []
    for e in sorted(elites, key=lambda r: float(r["objective_score"])):
        key = str(e.get("inchikey") or e.get("smiles"))
        if key in seen:
            continue
        seen.add(key)
        vals.append(float(e["objective_score"]))
    return _top_n(vals)


def _two_group_boxplot(
    *,
    agentic: list[float],
    dockstring: list[float],
    ylabel: str,
    title: str,
    path: Path,
) -> Path:
    n = min(len(agentic), len(dockstring), TOP_N)
    agentic = agentic[:n]
    dockstring = dockstring[:n]
    data = [agentic, dockstring]
    labels = [f"Agentic\n(top {n})", f"DOCKSTRING paper\n(top {n})"]

    # Agentic = diagram teal boxes; DOCKSTRING paper = diagram navy arrows/text.
    box_colors = (TEAL, NAVY)

    fig, ax = plt.subplots(figsize=(4.2, 2.45))
    bp = ax.boxplot(
        data,
        tick_labels=labels,
        patch_artist=True,
        widths=0.55,
        showfliers=True,
        flierprops={
            "marker": "o",
            "markersize": 4.5,
            "linestyle": "none",
            "markeredgewidth": 0.8,
        },
        medianprops={"color": "white", "lw": 2},
        whiskerprops={"color": NAVY, "lw": 1.2},
        capprops={"color": NAVY, "lw": 1.2},
        boxprops={"lw": 1.4},
    )
    for patch, flier, c in zip(bp["boxes"], bp["fliers"], box_colors):
        patch.set_facecolor(c)
        patch.set_edgecolor(c)
        patch.set_alpha(1.0)
        flier.set_markerfacecolor(c)
        flier.set_markeredgecolor(c)
        flier.set_alpha(1.0)

    ax.set_ylabel(ylabel, fontsize=9)
    ax.tick_params(axis="both", labelsize=8)
    ax.set_title(title, fontsize=9, color=NAVY, pad=4)
    ax.invert_yaxis()  # more negative (better) toward the top
    fig.savefig(path)
    plt.close(fig)
    return path


def _planner_critic_round_series() -> tuple[list[int], list[float], list[float]]:
    """Early planner-critic campaign: per-round best and running best."""
    path = ROOT / "docs" / "planner-critic-ten-round-extension.json"
    rows = json.loads(path.read_text(encoding="utf-8"))["round_comparison"]
    rows = sorted(rows, key=lambda r: r["round_number"])
    rounds = [int(r["round_number"]) for r in rows]
    best_round = [float(r["best_docking_score"]) for r in rows]
    running: list[float] = []
    cur: float | None = None
    for b in best_round:
        cur = b if cur is None or b < cur else cur
        running.append(cur)
    return rounds, best_round, running


def fig1_potency_over_time() -> Path:
    """Planner-critic running-best potency over rounds."""
    rounds, best_round, running = _planner_critic_round_series()

    fig, ax = plt.subplots(figsize=(4.2, 2.45))
    ax.scatter(
        rounds,
        best_round,
        s=22,
        color=TEAL,
        alpha=0.35,
        label="Best this round",
        zorder=2,
    )
    ax.step(rounds, running, where="post", color=TEAL, lw=2.2, label="Running best", zorder=3)
    ax.plot(
        rounds,
        running,
        "o",
        color=TEAL,
        ms=5,
        markeredgecolor=NAVY,
        markeredgewidth=0.8,
        zorder=4,
    )

    prev: float | None = None
    for r, b in zip(rounds, running):
        if prev is None or b < prev:
            ax.annotate(
                f"{b:.1f}",
                (r, b),
                textcoords="offset points",
                xytext=(5, 6),
                fontsize=7,
                color=NAVY,
                fontweight="bold",
            )
            prev = b

    ax.set_xlabel("Round", fontsize=9)
    ax.set_ylabel("F2 docking score", fontsize=9)
    ax.tick_params(axis="both", labelsize=8)
    ax.set_title("Potency over time", fontsize=9, color=NAVY, pad=4)
    ax.legend(frameon=False, fontsize=7, loc="best")
    ax.set_xlim(0.5, max(rounds) + 0.5)
    # More negative (better) toward the top.
    ax.invert_yaxis()
    path = OUT / "poster_potency_over_time.png"
    fig.savefig(path)
    plt.close(fig)
    return path


def fig2_boxplot_vs_ml() -> Path:
    agentic = _agentic_f2_top()
    dockstring = _top_n(_molopt_f2_docks_pooled(mw_max=550.0))
    return _two_group_boxplot(
        agentic=agentic,
        dockstring=dockstring,
        ylabel="F2 docking score",
        title="Agentic vs DOCKSTRING paper",
        path=OUT / "poster_boxplot_agentic_vs_ml.png",
    )


def fig3_qed_pen_vs_ml() -> Path:
    agentic = _agentic_qedpen_top()
    dockstring = _top_n(_molopt_qedpen_objectives_pooled())
    return _two_group_boxplot(
        agentic=agentic,
        dockstring=dockstring,
        ylabel=r"$f=\mathrm{F2}+10(1-\mathrm{QED})$",
        title="QED-penalized: Agentic vs DOCKSTRING paper",
        path=OUT / "poster_qed_pen_vs_ml.png",
    )


def main():
    _style()
    paths = [fig1_potency_over_time(), fig2_boxplot_vs_ml(), fig3_qed_pen_vs_ml()]
    for p in paths:
        print("wrote", p)


if __name__ == "__main__":
    main()
