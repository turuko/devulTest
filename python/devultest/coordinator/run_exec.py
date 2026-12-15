"""Runs inside devultest-run@<box>.service, as a user of its own with no network: the box's steps
(`devultest import`, then `devultest run`) in its tree, within one time limit, the output to log.txt
and how each step ended to exit.json. Standard library only - nothing of the coordinator is
imported here; what it writes is read by the coordinator as hostile input (166)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def main(root: Path) -> int:
    spec = json.loads((root / "private" / "spec.json").read_text(encoding="utf-8"))
    env = {**os.environ, **spec.get("env", {})}
    started = time.time()
    deadline = started + spec["timeout"]
    codes: list[int | None] = []
    timed_out = False
    steps = spec["steps"]
    with (root / "log.txt").open("w", encoding="utf-8") as log:
        for n, argv in enumerate(steps):
            print("$ " + " ".join(argv), file=log, flush=True)
            try:
                done = subprocess.run(argv, cwd=spec["cwd"], env=env, stdin=subprocess.DEVNULL, stdout=log,
                                      stderr=subprocess.STDOUT, timeout=max(1.0, deadline - time.time()))
                codes.append(done.returncode)
            except subprocess.TimeoutExpired:
                codes.append(None)
                timed_out = True
                break
            except OSError as e:                    # could not start: say why
                print(f"could not start: {e}", file=log, flush=True)
                codes.append(None)
                break
            if done.returncode != 0 and n < len(steps) - 1:     # an import that failed ends the run
                break
    (root / "exit.json").write_text(json.dumps({"codes": codes, "timed_out": timed_out,
                                                "seconds": round(time.time() - started, 1)}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))