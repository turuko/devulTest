"""Runs inside devultest-agent@<lease>.service, as devul-agent: reads the lease's spec, runs the
harness with its time limit, and records how it ended. Standard library only - nothing of the
coordinator is imported into the agent's process."""
from __future__ import annotations

import json
import subprocess
import sys
import time
import shutil
import urllib.request
from pathlib import Path


def main(root: Path) -> int:
    spec = json.loads((root / "private" / "spec.json").read_text(encoding="utf-8"))
    started = time.time()
    with (root / "output.json").open("w", encoding="utf-8") as out, \
            (root / "stderr.log").open("w", encoding="utf-8") as err:
        try:
            done = subprocess.run(spec["argv"], cwd=spec["cwd"], stdin=subprocess.DEVNULL, stdout=out,
                                  stderr=err, timeout=spec["timeout"])
            code, timed_out = done.returncode, False
        except subprocess.TimeoutExpired:
            code, timed_out = None, True
        except OSError as e:                        # the harness could not start: say why, for the lease
            err.write(f"could not start the harness: {e}\n")
            code, timed_out = None, False
    (root / "exit.json").write_text(json.dumps({"exit": code, "timed_out": timed_out,
                                                "seconds": round(time.time() - started, 1)}), encoding="utf-8")
    found = sorted(root.glob(spec.get("transcript", "claude/projects/**/*.jsonl")), key=lambda p: p.stat().st_mtime)
    if found:                                       # the harness's own transcript, kept for audit
        shutil.copyfile(found[-1], root / ("transcript" + found[-1].suffix))
    for folder in spec.get("remove", ["claude", "home"]):   # removed by their owner; the coordinator cannot
        shutil.rmtree(root / folder, ignore_errors=True)
    _tell_coordinator(root)
    return 0


def _tell_coordinator(root: Path) -> None:
    """The last word: the coordinator closes this lease now rather than at its next sweep. With the
    lease's own token, to its localhost address; a failure only means the sweep closes it."""
    try:
        server = json.loads((root / "private" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["devultest"]
        url = server["url"].rsplit("/mcp", 1)[0] + "/lease/ended"
        request = urllib.request.Request(url, data=b"{}", method="POST",
                                         headers={**server.get("headers", {}), "Content-Type": "application/json"})
        urllib.request.urlopen(request, timeout=5).read()
    except Exception:
        pass


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))