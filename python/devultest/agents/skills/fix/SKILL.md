---
name: fix
description: Change the project so a triaged work item no longer fails or moves - the code for fix_code, the tests for fix_test - proven by patched runs. Use when the coordinator starts you on a fix pass for an item.
allowed-tools: situation get_work get_run get_diff get_failures get_log get_commit history add_note heartbeat release start_run run_status test_patch submit_result propose_lesson
edits: true
---

# Fix a work item

The item has been triaged - by two models that agreed, or by the developer's verdict - as `fix_code` (the game is wrong) or `fix_test` (the test is wrong). Your job: change the project so the item's checks pass and its measurements return to the baseline, change nothing else, and show it with patched runs. The coordinator then runs your final worktree itself, over the default set, as the gate; a developer reads every line before anything is merged.

## What you may change

- **`fix_code`**: the project's code and data - never the suites folder. A code fix that passes by changing its test is no fix.
- **`fix_test`**: only the suites folder - never the code the test exercises.
- **Never**: the baselines, `.github/`, the kit (`addons/devultest/`), `devultest.toml`. A baseline that should change is the developer's to accept, not yours to edit.
- Your prompt names the exact folders. Edits outside them are refused by your tools, and the coordinator refuses a patch that touches them whatever your tools did.
- If the right fix needs a change you may not make - a code fix whose test is wrong too, or the other way round - make the part you may, and name the rest in `outside_scope`. Do not work round the rule.

## Rules

- The triage is where you start, not what you must believe. Read its evidence; if the runs say otherwise, say so in `open_questions` and fix what the runs show - or submit without a patch and say why.
- **The smallest change that fixes the cause.** No refactoring, renaming, reformatting or tidying beside it - every extra line is one more for the developer to review and one more way to move something else.
- **Never weaken a check to make it pass**: no deleted or skipped checks, no widened tolerances, no assertions loosened to fit the wrong value. The gate refuses a vanished check; a loosened one is for the developer to catch, so do not make them.
- Read before you edit: the failing check's group, the code it exercises, and what the first bad commit changed (`get_commit`).
- Your lease expires. `heartbeat` if you work longer; `release` with the reason if you stop without a result.

## Procedure

1. `get_work(item)`: the suite, its keys, the runs, the triage results and the verdict. The prompt names the commit your worktree is at and the run that still shows the failure there - the gate's reference.
2. `get_diff` and `get_failures` on that run: the exact checks failing and values moved, with before and after. `get_log` for a backtrace.
3. `get_commit` on the triage's first bad commit: what changed. A regression is usually a line in that diff; read the file as it is now in your worktree.
4. Find the cause in the files: search them, and read the code around what you find. Name it to yourself in one sentence before you edit.
5. Make the change, with your own tools - the prompt names them.
6. `test_patch` with the item's suite, then `run_status(request, wait=120)` until it is done. Read the run with `get_diff` and `get_failures`: the item's keys should be gone, and nothing new failing or moved. You have a few patched runs - the prompt says how many; spend them on evidence, not on guessing.
7. If something else moved, decide whether your change should have moved it. If not, narrow the change and test again. If it should, say why in `risks`.
8. Once the suite is right, one `test_patch` with no suites - the default set - so the gate holds no surprise. Keep a run for it: it is the last thing you do before submitting.
9. `submit_result(item, "fix", result)`. If it is rejected, read every reason, correct it, submit again. Leave the worktree as your final patch: what is in it when you stop is what the gate runs.
10. If this skill did not fit what you found, `propose_lesson` for it, naming the item.

## A good result

- `files` lists every file your final worktree changes, each with the reason in a sentence a reviewer can check against the diff.
- `test_runs` lists the `test_patch` request ids your conclusion rests on, in the order you ran them.
- `confidence` is how sure you are the cause is fixed, not only the symptom.
- `risks` names what else your change could affect and why you think it does not - or that it does, and why that is right.
- `outside_scope` names each change you needed but could not make, with the path and what it should be.
- With no patch - you could not find or make the fix - `files` is empty and `summary` and `open_questions` say what you found and what would settle it.
- `summary` is a few sentences a developer can act on without reading the transcript: the cause, the change, and what the runs showed.