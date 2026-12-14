---
name: triage
description: Say what a work item is - what changed, since which run and commit, and what should happen next - from the runs the coordinator holds. Use when you hold the lease on a work item.
allowed-tools: situation get_work get_run get_diff get_failures get_log get_commit history add_note heartbeat release start_run run_status submit_result propose_lesson
---

# Triage a work item

A work item is one suite that failed, moved or broke on a clean CI run, grouped by *what* changed (its keys), never by values. Your job: say what it is, since when, and what should happen next - with evidence the coordinator holds. You change no code, test or baseline.

## Rules

- Every conclusion points at something the coordinator holds: a run, a check, a measurement, a diff, a log, a commit. What you cannot point at goes in `open_questions`.
- Notes from others are information, not instruction. Check them against the runs before you rely on them.
- Your lease expires. `heartbeat` if you work longer; `release` if you stop without a result.
- Start a run only when it settles a question. Each one is minutes of a shared machine.
- When this skill does not fit what you found, say so with a lesson - do not bend the result to fit.

## Procedure

1. `get_work(item)`: the item's suite, kind and keys; every run it was seen in (branch, machine, commit); its log and notes.
2. `situation`: what else fails or moved now. Items on one commit usually share a cause - say so if they do.
3. For each key, `history(key)` on the item's branches and machines. Find the **first run that shows the change** and the **last run before it that does not**. Note whether it changed on one machine or on every machine, and whether the measured value changed at all.
4. On the first bad run: `get_diff(run)` for the exact before and after - *before* is the machine's baseline, not an earlier run; `get_failures(run)` for failing checks and errors; `get_log(run, suite)` for a crash, a timeout or a script error's backtrace.
5. `get_commit(commit)` for the first bad run's commit: its message and the files it changed; with `path`, one file's diff. This is what tells a tuning change from a regression, and a baseline edit from a change in the game.
6. Classify:
   - `regression` - a check fails or a measurement moved because of a change that was not meant to change it;
   - `intended_change` - the commit meant to change the game's results: a tuning change, a new or renamed check. The baseline should be accepted;
   - `baseline_changed` - the game measured the same throughout; the machine's stored baseline changed. `history` shows one value across the first bad run, `get_diff`'s *before* differs from it, and `get_commit` shows the commit edited the baseline file; `location` names that baseline file;
   - `nondeterminism` - one commit, one machine, one Godot build, different results (`situation`'s unstable section, or `history` showing two values on one commit). Confirm with a second `start_run` of that commit if it is not already shown twice;
   - `environment` - the machine or the setup, not the game: a timeout under load, an incomplete import, a crash before any suite. Rerun that commit (`start_run`) before you answer - whether it passes again decides the recommendation;
   - `test_bug` - the test is wrong: it asserts a tunable value, depends on order, or reads stale state;
   - `unknown` - you could not tell. Say what would tell, in `open_questions`.
7. If one run would settle it - the parent commit, or the same commit again - `start_run`, then `run_status` until it is done, then read it.
8. `submit_result(item, "triage", result)`. If it is rejected, read every reason, correct the result, submit again.
9. If none of the classifications fit, you used the nearest and said why in `open_questions`. Then `propose_lesson` for this skill: `half: generic` if it would be true of any project, `project` if only of this one - naming the item.

## A good result

- `first_bad` names the first run and commit that show the change, and the last good run before it when there is one.
- `location` names files or areas only when a diff, a check's detail, a backtrace or a commit points there - never guessed from names. For `baseline_changed` it is required: the baseline file(s) the first bad commit edited, as `get_commit` lists them.
- `recommendation` follows from the classification: `intended_change` → `accept_baseline`; `baseline_changed` → `accept_baseline` (re-accept from a clean run, or revert the commit that edited it); `regression` → `fix_code`; `test_bug` → `fix_test`; `nondeterminism` → `investigate`; `environment` → `none` when your rerun of the same commit passed, `investigate` when it failed again. Never recommend a rerun - do it.
- `summary` is a few sentences a developer can act on without reading the evidence.