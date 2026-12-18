"""Human-friendly CLI output; scientific state and saved reports stay unchanged."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text


@contextmanager
def terminal_stream():
    """Keep progress visible while inherited stdout/stderr go to the diagnostic log."""
    try:
        fd = os.dup(sys.stderr.fileno())
    except (AttributeError, OSError, ValueError):  # in-memory streams used by callers/tests
        yield sys.stderr
    else:
        with os.fdopen(fd, "w", encoding="utf-8", buffering=1) as stream:
            yield stream


@contextmanager
def capture_diagnostics(enabled=True):
    """Capture Python, native libraries, and inherited subprocess output in CLI mode.

    File descriptors must be redirected as well as Python streams: ChemProp starts
    a subprocess. This is process-wide and deliberately confined to the serial CLI.
    """
    if not enabled:
        yield None
        return
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="workflow-", suffix=".log",
                                     delete=False) as log:
        saved = []
        try:
            sys.stdout.flush()
            sys.stderr.flush()
            for fd in (1, 2):
                saved.append((fd, os.dup(fd)))
                os.dup2(log.fileno(), fd)
            with redirect_stdout(log), redirect_stderr(log):
                yield Path(log.name)
        finally:
            log.flush()
            for fd, original in reversed(saved):
                os.dup2(original, fd)
                os.close(original)


def save_diagnostics(path, directory):
    """Keep each invocation's diagnostics separate; discard empty logs on cached runs."""
    if path is None:
        return None
    if not path.stat().st_size:
        path.unlink()
        return None
    if directory is not None:
        destination = directory / "logs" / path.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        # The temp directory can be on another filesystem.
        import shutil
        shutil.move(str(path), destination)
        return destination
    return path


class TerminalOutput:
    """Render structured progress events without parsing user-visible log sentences."""
    # Planning is shown when the Strategy Planner runs; otherwise it is marked skipped.
    PHASES = ("Planning", "Generation", "Chemistry", "Scoring", "Selection", "Docking")
    STATES = {"pending": ("·", "dim"), "running": ("›", "cyan"), "done": ("✓", "green"),
              "saved": ("↺", "cyan"), "skipped": ("–", "dim"), "failed": ("!", "yellow")}

    def __init__(self, stream, *, verbose=False, json_output=False, console=None):
        self.console = console or Console(file=stream, highlight=False, markup=False)
        self.console.width = min(96, self.console.width)
        self.verbose, self.json_output = verbose, json_output
        self.rows = {name: {"state": "pending", "detail": "waiting", "seconds": None} for name in self.PHASES}
        self.heading, self.run_id, self.round_id = "WORKFLOW", "", 1
        self.saved, self.resumed, self.calls = False, False, None
        self.docked, self.dock_total = {}, 0
        self.dock_seconds = 0.0
        self.problems = []
        self.live = None

    def __call__(self, message):
        self.event(message)

    def setup(self):
        if not self.json_output:
            self.console.print("Checking configuration and model setup…", style="dim")

    def enable_analysis(self):
        self.rows["Analysis"] = {"state": "pending", "detail": "waiting", "seconds": None}

    def enable_evaluation(self, *, critic=False):
        """Show optional Evaluation / Critic rows when those agents are configured."""
        # Insert before Analysis when present so the post-docking review order is clear.
        items = list(self.rows.items())
        rebuilt = {}
        inserted = False
        for name, row in items:
            if name == "Analysis" and not inserted:
                rebuilt["Evaluation"] = {"state": "pending", "detail": "waiting", "seconds": None}
                if critic:
                    rebuilt["Critic"] = {"state": "pending", "detail": "waiting", "seconds": None}
                inserted = True
            rebuilt[name] = row
        if not inserted:
            rebuilt["Evaluation"] = {"state": "pending", "detail": "waiting", "seconds": None}
            if critic:
                rebuilt["Critic"] = {"state": "pending", "detail": "waiting", "seconds": None}
        self.rows = rebuilt

    def next_batch(self, config, generation):
        """Ask only after streams/live rendering are restored; Enter never starts work."""
        backend = generation.get("backend")
        live = backend in {"nrp_chat_completions_v1", "team_molecular_designer_v1"}
        action = "Generate another batch" if live else "Evaluate supplied proposals again"
        if live:
            if backend == "team_molecular_designer_v1":
                workers = generation.get("max_workers") or len(config.seeds)
                calls = workers * generation["max_attempts_per_seed"]
                planner = generation.get("planner") or {}
                if planner.get("enabled", False):
                    calls += int(planner.get("max_attempts", 2))
            else:
                calls = 1
            generation_note = f"NRP LLM: {generation['model']} · up to {calls} new request(s)"
        else:
            generation_note = "Fixed proposals · no LLM calls or new molecules"
        details = (f"Same seeds and settings · up to {config.max_proposals} proposals\n"
                   f"{generation_note}\n"
                    f"Docking budget per {config.docking_budget_scope}: {config.docking_budget} attempt(s) "
                   f"· up to {min(config.docking_batch_size, config.docking_budget)} docked this round\n"
                   "Fresh run ID · round 1 · earlier results are kept")
        if config.dock_seed_baseline:
            details += "\nSeed baseline uses one docking attempt when first evaluated; later rounds reuse it."
        self.console.print(Panel(Group(
            Text(f"[n] {action}", style="bold cyan"),
            Text("[Enter] Exit"), Text(""), Text(details, style="dim")),
            title="NEXT ACTION", title_align="left", box=box.ROUNDED, border_style="cyan"))
        while True:
            try:
                choice = self.console.input(Text("Your choice [Enter to exit]: ", style="bold cyan")).strip().lower()
            except (EOFError, KeyboardInterrupt):
                self.console.print()
                return False
            if choice in {"", "q", "exit"}:
                return False
            if choice == "n":
                return True
            self.console.print("Type n for a new experiment, or press Enter to exit.", style="yellow")

    def _render(self):
        table = Table.grid(padding=(0, 1), expand=True)
        table.add_column(width=1)
        table.add_column(style="bold", width=11)
        table.add_column(ratio=1)
        table.add_column(justify="right", width=8)
        for name, row in self.rows.items():
            marker, color = self.STATES[row["state"]]
            duration = "saved" if row["state"] == "saved" else (
                f"{row['seconds']:.1f}s" if row["seconds"] is not None else "")
            if row["state"] == "running":
                duration = f"{time.monotonic() - row.get('started', time.monotonic()):.1f}s"
            table.add_row(Text(marker, style=color), Text(name, style="bold"), Text(row["detail"]), Text(duration, style="dim"))
        header = Text(f"{self.run_id}  ·  Round {self.round_id}", style="bold")
        parts = [header]
        if self.saved:
            parts.append(Text("No new LLM calls, scoring, or docking.\nScores and usage below come from the saved round.", style="cyan"))
        elif self.resumed:
            parts.append(Text("Completed work is reused; unfinished stages are recovered.", style="cyan"))
        parts.extend([Text(""), table])
        return Panel(Group(*parts), title=self.heading.upper(), title_align="left", box=box.ROUNDED, border_style="cyan")

    def _update(self, phase, state, detail=None, seconds=None):
        row = self.rows[phase]
        previous_state = row["state"]
        # A count update must not make reused work appear to have run again.
        if row["state"] == "saved" and state == "done":
            state = "saved"
        row.update(state=state, detail=detail or row["detail"])
        if seconds is not None:
            row["seconds"] = seconds
        if state == "running":
            row.setdefault("started", time.monotonic())
        if self.json_output or self.verbose:
            return
        if self.live:
            self.live.update(self._render(), refresh=True)
        else:
            if state != "running" or previous_state != "running":
                marker, color = self.STATES[state]
                duration = f"  {row['seconds']:.1f}s" if row.get("seconds") is not None else ""
                self.console.print(Text(f"  {marker} {phase:<11} {row['detail']}{duration}", style=color))

    def event(self, message, *, kind=None, **data):
        # Strategy notifies after planning is done, so update detail only.
        if kind == "strategy":
            stance = data.get("stance") or "n/a"
            planning = self.rows["Planning"]["state"]
            state = planning if planning not in {"pending", "running"} else "done"
            self._update("Planning", state, f"strategy={stance}")
            if self.verbose or self.live is None:
                self.console.print(Text(message, style="green"))
        elif self.verbose:
            self.console.print(Text(message))
        if kind == "run":
            if data.get("seed_baseline") and "Baseline" not in self.rows:
                self.rows = {"Baseline": {"state": "pending", "detail": "waiting", "seconds": None}, **self.rows}
            self.heading, self.run_id, self.round_id = data["heading"], data["run_id"], data["round_id"]
            self.saved = data["saved"]
            self.resumed = self.heading == "Resuming unfinished round"
            if self.saved:
                for name in self.PHASES:
                    self.rows[name].update(state="saved", detail="using saved results")
                if "Baseline" in self.rows:
                    self.rows["Baseline"].update(state="saved", detail="using saved result")
            if not self.verbose and not self.json_output:
                if self.console.is_terminal and not self.console.is_dumb_terminal:
                    self.live = Live(self._render(), console=self.console, get_renderable=self._render,
                                     refresh_per_second=4, redirect_stdout=False, redirect_stderr=False)
                    self.live.start(refresh=True)
                else:
                    self.console.print(Text(f"\n{self.heading.upper()}  {self.run_id} · Round {self.round_id}", style="bold cyan"))
                    if self.saved:
                        self.console.print("No new LLM calls, scoring, or docking. Scores and usage are from the saved round.")
                    elif self.resumed:
                        self.console.print("Completed work is reused; unfinished stages are recovered.")
        elif kind == "stage":
            self._stage(**data)
        elif kind == "counts":
            state = "failed" if data.get("failed") else "skipped" if data.get("skipped") else "done"
            self._update(data["phase"], state, data["detail"])
        elif kind == "usage":
            self.calls = data["calls"]
        elif kind == "docking":
            self.dock_total = data["total"]
            self._update("Docking", "running" if self.dock_total else "skipped",
                         f"0 / {self.dock_total} completed" if self.dock_total else "no molecules selected")
        elif kind == "budget":
            for phase in self.PHASES:
                self._update(phase, "skipped", "docking budget exhausted")
        elif kind == "analysis":
            self._update("Analysis", data["state"], data.get("detail"), data.get("seconds"))

    def _stage(self, stage, state, payload=None, seconds=None, detail=None):
        if stage.startswith("baseline_docking:"):
            self.rows.setdefault("Baseline", {"state": "pending", "detail": "waiting", "seconds": None})
            if state == "running":
                detail = "docking seed"
            if state in {"done", "saved"}:
                status = (payload or {}).get("status", "not_attempted")
                detail = f"seed: {status}"
                state = state if status == "completed" else "failed"
            if state == "failed":
                self.problems.append("Seed baseline unavailable; candidate comparisons remain unknown.")
            self._update("Baseline", state, detail, seconds)
            return
        phase = {
            "planning": "Planning",
            "generation": "Generation",
            "screening": "Chemistry",
            "prediction_batch": "Scoring",
            "selection": "Selection",
            "evaluation": "Evaluation",
            "critic": "Critic",
        }.get(stage)
        if state == "failed":
            self.problems.append(f"{phase or 'Docking'}: {detail or 'failed'}")
        if stage.startswith("docking:"):
            self.dock_seconds += seconds or 0
            if state in {"done", "saved"}:
                self.docked[stage] = (payload or {}).get("status", "skipped")
                if (payload or {}).get("error_type"):
                    self.problems.append(f"Docking: {payload['error_type']}")
                ok = sum(value == "completed" for value in self.docked.values())
                failed = sum(value in {"failed", "interrupted"} for value in self.docked.values())
                detail = f"{ok} succeeded · {failed} failed · {len(self.docked)} / {self.dock_total} processed"
                state = "failed" if failed else "done" if len(self.docked) == self.dock_total else "running"
            self._update("Docking", state, detail or "docking in progress", self.dock_seconds)
            return
        if phase is None:
            return
        if phase in {"Evaluation", "Critic"} and phase not in self.rows:
            self.rows[phase] = {"state": "pending", "detail": "waiting", "seconds": None}
        # Runs without a Strategy Planner never emit a planning stage — skip the row.
        if phase == "Generation" and self.rows["Planning"]["state"] == "pending":
            self._update("Planning", "skipped", "planner disabled")
        if payload is not None:
            if phase == "Planning":
                if payload.get("stop"):
                    detail = "stopped"
                else:
                    n_workers = len(payload.get("workers") or [])
                    source = (payload.get("meta") or {}).get("source")
                    detail = f"{n_workers} workers"
                    if source:
                        detail += f" · {source}"
            elif phase == "Generation":
                detail = f"{len(payload['proposals'])} proposals"
                if state == "saved":
                    detail += " · saved responses"
                elif self.calls is not None:
                    detail += f" · {self.calls} new NRP request(s)"
                elif not payload.get("usage", {}).get("api_calls"):
                    detail += " · fixed proposals"
            elif phase == "Chemistry":
                valid = sum(bool(row.get("canonical_smiles")) for row in payload)
                duplicates = sum(row["status"] == "duplicate" for row in payload)
                detail = f"{valid} valid · {duplicates} duplicates"
            elif phase == "Selection":
                detail = f"{len(payload)} selected"
            elif phase == "Scoring":
                detail = f"{len(payload)} scored"
        self._update(phase, state, detail or ("using saved results" if state == "saved" else "running…"), seconds)

    def stop(self):
        if self.live:
            self.live.stop()
            self.live = None

    def error(self, message):
        for phase, row in self.rows.items():
            if row["state"] == "running":
                self._update(phase, "failed", "interrupted or failed; see details below")
        self.stop()
        self.console.print(Panel(Text(message), title="ATTENTION", title_align="left", border_style="red"))

    def finish(self, summary, directory, *, analysis=None, analysis_failed=False, log=None,
               qed_pen=False):
        self.stop()
        if self.json_output:
            print(json.dumps(summary, indent=2))
            if log:
                self.console.print(Text(f"Diagnostics: {log}"))
            return
        counts = summary["counts"]
        title = summary["status"].replace("_", " ").upper()
        if analysis_failed:
            title += " · ANALYSIS INCOMPLETE"
        color = "green" if summary["status"] == "completed" and not analysis_failed else "yellow"
        content = [Text(f"{counts['proposed']} proposed  →  {counts['valid_proposals']} valid  →  "
                        f"{counts['predicted']} scored  →  {counts['docking_succeeded']} docked", style="bold")]
        if summary["is_synthetic"]:
            content.append(Text("DEMO · prediction and/or docking scores are synthetic", style="yellow"))
        content.append(Text(f"Recorded stage time: {summary['compute_seconds_recorded']:.1f}s (saved round total)", style="dim"))
        self.console.print(Panel(Group(*content), title=title, title_align="left", border_style=color, box=box.ROUNDED))
        if "seed_baseline" in summary:
            baseline = summary["seed_baseline"] or {}
            table = Table.grid(padding=(0, 2))
            table.add_row("Seed", Text(baseline.get("candidate_id", "not registered")))
            table.add_row("Status", Text(baseline.get("status", "not attempted")))
            table.add_row("Docking score", self._measurement(baseline.get("measurement")))
            self.console.print(Panel(table, title="SEED BASELINE", title_align="left", box=box.ROUNDED))

        best = summary.get("best_docked_this_round")
        best_obj = None
        if qed_pen:
            eval_path = Path(directory) / "multi_metric_evaluation.json"
            if eval_path.is_file():
                from .qed_pen import best_objective_row
                evaluation = json.loads(eval_path.read_text(encoding="utf-8"))
                best_obj = best_objective_row(list(evaluation.get("molecules") or []))
        if qed_pen and best_obj is not None:
            table = Table.grid(padding=(0, 2))
            table.add_column(style="dim")
            table.add_column()
            table.add_row("Candidate", Text(str(best_obj.get("candidate_id") or "—")))
            table.add_row("f = F2 + 10(1−QED)", Text(f"{best_obj['objective_score']:.3f}"))
            table.add_row("Docking (F2)", Text(f"{best_obj['docking_score']:.3f} kcal/mol"))
            table.add_row("QED", Text(f"{best_obj['qed']:.3f}"))
            table.add_row("Preference", "Lower f is better")
            self.console.print(Panel(table, title="BEST f THIS ROUND (QED-pen)", title_align="left", box=box.ROUNDED))
        elif best:
            # Match by identity: the best prediction may belong to a different molecule.
            rows = json.loads((directory / "candidates.json").read_text())
            prediction = next((row.get("prediction") for row in rows if row.get("candidate_id") == best["candidate_id"]), None)
            table = Table.grid(padding=(0, 2))
            table.add_column(style="dim")
            table.add_column()
            table.add_row("Candidate", Text(best["candidate_id"]))
            table.add_row("Predicted score", self._measurement(prediction))
            table.add_row("Docking score", self._measurement(best["measurement"]))
            if "seed_baseline" in summary:
                delta = next((row.get("seed_baseline_improvement") for row in rows
                              if row.get("candidate_id") == best["candidate_id"]), None)
                table.add_row("Improvement vs seed", "not available" if delta is None else
                              f"{delta:+.3f} {best['measurement']['units']} (positive = better)")
            direction = best["measurement"]["direction"]
            table.add_row("Endpoint", Text(best["measurement"]["endpoint"]))
            table.add_row("Preference", "Lower is better" if direction == "minimize" else "Higher is better")
            self.console.print(Panel(table, title="BEST DOCKED THIS ROUND", title_align="left", box=box.ROUNDED))
        else:
            self.console.print("No successful docking in this round.", style="yellow")

        usage = summary.get("generation_usage") or {}
        tokens = (usage.get("tokens") or {}).get("total_tokens")
        token_text = f"{tokens:,}" if tokens is not None else "not reported"
        if usage.get("token_usage_complete") is False and tokens is not None:
            token_text += " (partial)"
        budget = summary["budget"]
        table = Table.grid(padding=(0, 2))
        table.add_column(style="dim")
        table.add_column()
        table.add_row("LLM requests · round", str(usage.get("api_calls", 0)))
        table.add_row("Tokens · round", token_text)
        table.add_row("Dock budget", f"{budget['used']}/{budget['limit']} · {budget['remaining']} left")
        if self.saved or self.resumed:
            table.add_row("New NRP requests now", str(self.calls or 0))
        self.console.print(Panel(table, title="USAGE · SAVED TOTALS" if self.saved else "USAGE", title_align="left", box=box.ROUNDED))

        excluded = ((analysis or {}).get("selection") or {}).get("excluded", [])
        best_predicted = (summary.get("best_predicted") or {}).get("candidate_id")
        reasons = next((entry["reasons"] for entry in excluded if entry["candidate_id"] == best_predicted), [])
        if reasons:
            reason = "3D embedding failed" if reasons == ["not_dockable:embedding_failed"] else ", ".join(reasons)
            self.console.print(Text(f"Selection note: the highest-predicted candidate was excluded ({reason}).", style="yellow"))
        for problem in dict.fromkeys(self.problems):
            self.console.print(Text(problem, style="yellow"))
        self.console.print(Text("Computational scores; not experimental potency.", style="dim"))
        self.console.print(Text(f"\nResults: {self._path(directory)}"))
        if analysis is not None:
            self.console.print("Reports: docking_analysis.json · docking_ranking.csv · elites.json", style="dim")
        if log:
            self.console.print(Text(f"Diagnostics: {self._path(log)}", style="dim"))

    @staticmethod
    def _path(path):
        try:
            return str(path.relative_to(Path.cwd()))
        except ValueError:
            return str(path)

    @staticmethod
    def _measurement(value):
        return Text(f"{value['score']:.3f} {value['units']}") if value else Text("not available", style="dim")
