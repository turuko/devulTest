# devulTest

Structured test results, baselines and agents for Godot projects.

devulTest runs a Godot project's test suites headless, writes every check and
measurement as structured results, and compares each run with a baseline kept
per machine. A run answers one question by itself: *does everything still do
what it did before?* An optional coordinator collects runs from CI and other
machines, and lets AI agents investigate failures over MCP.

> **Status:** 0.9.x, pre-1.0. Built alongside one game and used daily there;
> interfaces may still change between minor versions.

## The parts

| Part | What it is | Where |
| --- | --- | --- |
| **The kit** | A Godot addon (GDScript): the base class suites extend, and the entry scene a run starts in | `godot/addons/devultest/` |
| **The runner** | The `devultest` command (Python, standard library only): runs suites, judges them, diffs and accepts baselines, reports | `python/devultest/` |
| **The coordinator** | Optional (`devultest[coordinator]`): a service that stores pushed runs, raises work items from CI failures, serves MCP tools to agents and can start sandboxed agents | `python/devultest/coordinator/` |

## Requirements

- Godot 4.x (developed against 4.7.1)
- Python 3.11 or newer

## Install

```sh
git clone https://github.com/turuko/devulTest.git
cd devulTest
pip install -e .                    # the runner
pip install -e ".[coordinator]"     # only on the machine that runs the coordinator
```

Install it editable (`-e`): `devultest sync` copies the kit from this checkout.

## Set up a project

**1. The project file**: `devultest.toml` at the project's root:

```toml
[project]
name = "my-game"
godot = "4.7.1"

[paths]
results = ".devultest/results"
baselines = "baselines"
suites = "tests"

[machines.pc-windows]
platform = "windows"
rendered = true

[sets]
all = { suites = ["*"] }
```

**2. The machine file**: where Godot is on this machine, and which of the
project's machines it is. `%APPDATA%\devultest\machine.toml` on Windows,
`~/.config/devultest/machine.toml` elsewhere (or set `DEVULTEST_MACHINE_FILE`):

```toml
name = "pc-windows"
godot = "C:/Godot/Godot_v4.7.1-stable_mono_win64.exe"
jobs = 2
```

**3. The kit**: from the project's folder:

```sh
devultest check     # reads both files and says what they hold
devultest sync      # copies the kit into addons/devultest/
devultest import    # imports the project's resources, as the editor would
```

**4. A suite**: any folder under `tests/` with a `suite.gd`:

```gdscript
extends DevulSuite

const TAGS := ["fast"]
const TIMEOUT := 30

func on_ready() -> void:
    section("arithmetic")
    check("two and two", 2 + 2 == 4)
    measure("speed.top", 320.0)
    end_section()
    quit(EXIT_OK)
```

`examples/minimal/` is a complete project using every call.

## Run

```sh
devultest list               # the suites Godot finds, and what they declare
devultest run                # every suite, judged against this machine's baseline
devultest run arithmetic     # one suite
devultest report             # the latest run's report
devultest diff               # the latest run against the baseline, or against another run
devultest accept <run>       # make a run this machine's baseline
```

`run` exits **0** when nothing changed, **1** on a failure, **2** when
something moved against the baseline, and **3** when the setup is broken. A
baseline changes only when someone accepts a run: nothing accepts one
automatically.

## CI

Run `devultest import` and `devultest run` on a runner that has Godot, and
publish `devultest report --format md` as the job summary. With a coordinator,
a last step `devultest push <run>` sends the run to it
(`DEVULTEST_COORDINATOR` and `DEVULTEST_COORDINATOR_TOKEN`).

## The coordinator

`devultest serve` runs it, configured by `/etc/devultest/coordinator.toml`. It
keeps every pushed run in SQLite; answers `devultest situation` (what fails now
and since when) and `devultest history <key>`; raises a work item for each
distinct failure CI reports; and serves MCP tools that let an agent read runs,
diffs and logs, take notes, claim work and start runs. With agent profiles
configured, it starts a sandboxed agent for each new work item and checks the
agent's result against the skill's schema. `devultest fleet …` administers it
on its own machine.

**Keep it off the public internet.** It is built to sit on a private network
(for example Tailscale), behind tokens with scopes, each shown once and stored
only as a hash.

## Versioning

The kit's version (`devul_version.gd`) and the runner's must share their major
and minor numbers. A patch release of the runner or coordinator needs no
re-sync.

## Licence

MIT; see [LICENSE](LICENSE).

The example project's `icon.svg` is the Godot icon, by Andrea Calabró,
licensed CC BY 4.0.