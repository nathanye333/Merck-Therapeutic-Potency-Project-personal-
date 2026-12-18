"""Back off and retry failed Designer workers without replaying successful calls."""

import json
import math
import time
from collections import Counter

from .state import write_json


_DELAYS = (15, 30)
_TRANSIENT = {
    "APITimeoutError", "TimeoutError", "APIConnectionError", "RateLimitError", "InternalServerError",
}


def _retryable_workers(directory):
    workers = sorted(
        worker for worker in directory.glob("worker_*")
        if (worker / "designer_response.json").is_file()
    )
    failed = 0
    retryable = []
    for worker in workers:
        if json.loads((worker / "designer_response.json").read_text(encoding="utf-8")).get("candidates"):
            continue
        failed += 1
        outstanding = [
            path for path in worker.glob("attempt_*/request.json")
            if not path.with_name("response.json").exists()
        ]
        if not outstanding or any(not path.with_name("error.json").exists() for path in outstanding):
            continue
        errors = [
            json.loads(path.with_name("error.json").read_text(encoding="utf-8"))
            for path in outstanding
        ]
        if all(
            error.get("error_type") in _TRANSIENT
            or error.get("http_status") == 429
            or (type(error.get("http_status")) is int and 500 <= error["http_status"] < 600)
            for error in errors
        ):
            retryable.append(worker.name)
    return len(workers), failed, retryable


def run_designer_with_backoff(directory, generate, *, notify):
    """Retry only failed workers after a majority failure, across at most two waves.

    The original attempts are archived inside the generation directory. A saved
    wave decision survives interruption, including the wait and any archive moves.
    Successful workers re-read their original cached responses.
    """
    result = None
    waves = []
    for index, delay in enumerate(_DELAYS, 1):
        archive = directory / f"backoff_{index:02d}"
        manifest = archive / "wave.json"
        if manifest.exists():
            wave = json.loads(manifest.read_text(encoding="utf-8"))
            waves.append(wave)
            if wave.get("completed"):
                continue
        else:
            if result is None:
                result = generate()
            workers, failed, retryable = _retryable_workers(directory)
            if failed * 2 <= workers or not retryable:
                break
            wave = {
                "workers": retryable, "failed": failed, "scheduled_workers": workers,
                "delay_seconds": delay, "not_before": time.time() + delay,
            }
            archive.mkdir(exist_ok=True)
            write_json(manifest, wave)
            waves.append(wave)

        wait = max(0, wave["not_before"] - time.time())
        notify(
            f"NRP: {wave['failed']}/{wave['scheduled_workers']} Designers returned no proposals. "
            f"Retrying {len(wave['workers'])} after {math.ceil(wait)}s."
        )
        if wait:
            time.sleep(wait)
        for name in wave["workers"]:
            if not (archive / name).exists():
                (directory / name).rename(archive / name)
        result = generate()
        wave["completed"] = True
        write_json(manifest, wave)

    if result is None:
        result = generate()
    if waves:
        from .team_generation import saved_usage

        usage = saved_usage(directory)
        tokens = Counter(usage["tokens"] or {})
        for index in range(1, len(waves) + 1):
            name = f"backoff_{index:02d}"
            archived = saved_usage(directory / name)
            usage["api_calls"] += archived["api_calls"]
            usage["token_usage_complete"] &= archived["token_usage_complete"]
            usage["calls"].extend({**call, "attempt": f"{name}/{call['attempt']}"} for call in archived["calls"])
            tokens.update(archived["tokens"] or {})
        usage["tokens"] = dict(tokens) or None
        usage["backoff_waves"] = waves
        write_json(directory / "usage.json", usage)
        result["usage"] = usage
    return result
