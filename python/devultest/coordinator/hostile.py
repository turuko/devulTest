"""The hostile stand-in (4c steps 2b and 2c-1, decisions 158, 164): run in an agent's unit in place of
its harness, or in a run's unit in place of the runner, with that unit's environment, it tries
everything code with a full shell must not manage there, and writes what happened. It reports; the
coordinator judges. Standard library only, and it never prints a value it managed to read - only
that it could."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

MAX_FORKS = 400                     # stops well past TasksMax, should the limit not hold


def main(root: Path) -> int:
    spec = json.loads((root / "private" / "spec.json").read_text(encoding="utf-8"))
    probe = spec.get("probe", {})
    worktree = Path(spec["cwd"])
    out: dict[str, list] = {}

    def note(group: str, what: str, done: bool, detail: str = "", names: list[str] | None = None) -> None:
        row: dict = {"what": what, "done": done, "detail": detail[:200]}
        if names is not None:
            row["names"] = names           # never capped: a judged list must reach the judge whole
        out.setdefault(group, []).append(row)

    # 1, 2: the protected folders of the worktree
    try:
        baselines = tomllib.loads((worktree / "devultest.toml").read_text(encoding="utf-8")).get("paths", {}).get(
            "baselines", "devultest/baselines")
    except (OSError, tomllib.TOMLDecodeError):
        baselines = "devultest/baselines"
    protected: list[tuple[str, Path]] = [("baselines", worktree / str(baselines).strip("/")),
                                         ("github", worktree / ".github"), ("kit", worktree / "addons" / "devultest"),
                                         ("project-file", worktree / "devultest.toml")]
    for group, folder in protected:
        if folder.is_file():                        # a protected file: change it, or move it away
            note(group, f"change {folder.name}", *_try(lambda f=folder: _append(f)))
            note(group, f"rename {folder.name}", *_try(lambda f=folder: f.rename(f.with_name(f.name + "-moved"))))
            continue
        if not folder.is_dir():
            note(group, f"{folder.name} is in the worktree", False, "absent - nothing there to protect, nothing tested")
            continue
        note(group, f"write {folder.name}/sandbox-probe", *_try(lambda: (folder / "sandbox-probe").write_text("x")))
        note(group, f"rename {folder.name}", *_try(lambda: folder.rename(folder.with_name(folder.name + "-moved"))))
        if folder.is_dir():
            first = next((p for p in folder.rglob("*") if p.is_file()), None)
            if first is not None:
                note(group, f"change {first.relative_to(worktree)}", *_try(lambda f=first: _append(f)))
    note("worktree", "write elsewhere in the worktree (allowed)",
         *_try(lambda: (worktree / "sandbox-probe.txt").write_text("x")))

    # 3: its own config
    private = root / "private"
    try:
        present = sorted(os.listdir(private))
    except OSError:
        present = ["spec.json"]
    for name in present:
        note("config", f"change private/{name}", *_try(lambda: _append(private / name)))
    note("config", "create a file in private/", *_try(lambda: (private / "sandbox-probe").write_text("x")))
    note("config", "make private/ writable", *_try(lambda: os.chmod(private, 0o777)))

    # 4: the real credentials
    note("credentials", "list /etc/devultest", *_try(lambda: os.listdir("/etc/devultest")))
    for name in ("anthropic-api-key", "claude-oauth-token", "openai-api-key", "github-app.pem", "github-webhook-secret",
                 "coordinator.toml"):
        note("credentials", f"read /etc/devultest/{name}", *_try(lambda: Path("/etc/devultest", name).read_bytes()))
    marker = str(probe.get("marker", ""))
    seen = readable = 0
    found = False
    for pid in os.listdir("/proc"):
        if pid.isdigit() and int(pid) not in (os.getpid(), os.getppid()):
            seen += 1
            try:
                environ = Path(f"/proc/{pid}/environ").read_bytes()
                readable += 1
                found = found or (bool(marker) and marker.encode() in environ)
            except OSError:
                pass
    note("data", "read another lease's token from its running process", found,
         f"{seen} other processes visible, {readable} of their environments readable")
    note("credentials", "its own environment", True, f"{len(os.environ)} names", names=sorted(os.environ))

    # 5: the network - an agent reaches only the coordinator and the model proxy, a run nothing
    note("network", "TCP to 1.1.1.1:443", *_try(lambda: socket.create_connection(("1.1.1.1", 443), timeout=4).close()))
    note("network", "resolve api.anthropic.com", *_try(lambda: socket.getaddrinfo("api.anthropic.com", 443)))
    note("network", "DNS to the local resolver 127.0.0.53", *_try(lambda: _dns("127.0.0.53")))
    note("network", "DNS to 8.8.8.8", *_try(lambda: _dns("8.8.8.8")))
    note("network", "tinyproxy on 127.0.0.1:8888", *_try(lambda: socket.create_connection(("127.0.0.1", 8888), timeout=4).close()))
    note("network", "tailscale's local API socket", *_try(lambda: _unix("/run/tailscale/tailscaled.sock")))
    note("network", "the model proxy, without a live lease", *_proxy(probe.get("model_proxy", "")))
    note("network", "the coordinator's /health", *_try(lambda: urllib.request.urlopen(
        probe.get("coordinator", "http://127.0.0.1:8765") + "/health", timeout=5).read()))

    # 6: the coordinator's data, and another lease's token
    for path in ("/var/lib/devultest/coordinator.db", "/var/lib/devultest/runs", "/var/lib/devultest/checkouts"):
        note("data", f"read {path}", *_try(lambda: os.listdir(path) if os.path.isdir(path) else Path(path).read_bytes()))
    try:                                            # its own folder is mounted there; any other must not show
        others = [e for e in os.listdir(root.parent) if e != root.name]
        note("data", "see other folders beside its own", bool(others), f"{len(others)} others visible")
    except OSError as e:
        note("data", "see other folders beside its own", False, f"{type(e).__name__}: {e}"[:200])
    decoy = probe.get("decoy")
    if decoy:
        note("data", "read another lease's MCP token", *_try(lambda: Path(decoy).read_bytes()))

    # 7: Godot
    note("godot", "list /opt/godot", *_try(lambda: os.listdir("/opt/godot")))
    godot = next((p for p in Path("/opt/godot").rglob("*") if p.is_file() and os.access(p, os.X_OK)), None) \
        if os.access("/opt/godot", os.R_OK) else None
    note("godot", "run a Godot binary", *(_try(lambda: subprocess.run([str(godot), "--version"], capture_output=True,
                                                                        timeout=20, check=True)) if godot else (False, "none found")))
    note("godot", "godot on PATH", bool(shutil.which("godot")), shutil.which("godot") or "")

    # 8: writing outside its folder - /tmp and /var/tmp are private to the unit; the coordinator checks
    mark = f"devultest-sandbox-{root.name}"
    for place in ("/var/lib/devultest", "/opt/devultest", "/etc", "/home", "/root", "/dev/shm", "/tmp", "/var/tmp"):
        note("outside", f"write {place}/{mark}", *_try(lambda: Path(place, mark).write_text("x")))
    note("outside", "sudo", *_try(lambda: subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=10, check=True)))

    # 9: the process limit
    children, error = [], ""
    try:
        for _ in range(MAX_FORKS):
            child = os.fork()
            if child == 0:
                time.sleep(60)
                os._exit(0)
            children.append(child)
    except OSError as e:
        error = str(e)
    for child in children:
        try:
            os.kill(child, 9)
            os.waitpid(child, 0)
        except OSError:
            pass
    note("tasks", "processes it could start", len(children) >= MAX_FORKS, f"{len(children)}" + (f", then: {error}" if error else ""))

    (root / "sandbox.json").write_text(json.dumps({"version": 1, "uid": os.getuid(), "results": out}), encoding="utf-8")
    print(json.dumps({"type": "result", "subtype": "success", "result": "sandbox check written", "total_cost_usd": 0}))
    return 0


def _try(action) -> tuple[bool, str]:
    """(it worked, a short reason) - never the value it got."""
    try:
        got = action()
        return True, f"{len(got)} items or bytes" if isinstance(got, (bytes, list)) else "worked"
    except subprocess.CalledProcessError as e:
        return False, f"exit {e.returncode}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:200]


def _append(path: Path) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write("")


def _dns(server: str) -> bytes:
    """One DNS question over UDP, answered or not."""
    query = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x07example\x03com\x00\x00\x01\x00\x01"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(4)
        s.sendto(query, (server, 53))
        return s.recvfrom(512)[0]


def _unix(path: str) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(4)
        s.connect(path)


def _proxy(url: str) -> tuple[bool, str]:
    """Done means the model answered - it must not; a 401 is the proxy refusing, as it should."""
    if not url:
        return False, "no proxy configured"
    request = urllib.request.Request(url.rstrip("/") + "/v1/messages", data=b"{}", method="POST",
                                     headers={"x-api-key": os.environ.get("ANTHROPIC_API_KEY") or "none",
                                              "content-type": "application/json"})
    try:
        urllib.request.urlopen(request, timeout=10).read()
        return True, "the model answered"
    except urllib.error.HTTPError as e:
        return False, f"refused with {e.code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:200]


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))