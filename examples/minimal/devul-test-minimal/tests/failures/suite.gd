extends DevulSuite
## Fails on purpose, in every way the runner must report: an unexpected error, an expected one
## that never comes, a failing check, and a group a script error stops before done().

const TAGS := ["fails"]
const TIMEOUT := 30


func on_ready() -> void:
	section("errors")
	push_error("unexpected on purpose")
	expect_error("never happens")
	check("a failing check", false, "on purpose")
	end_section()
	await run_group("broken", preload("res://tests/failures/broken.gd"))
	await run_group("errors after a wait", preload("res://tests/failures/after_wait.gd"), 10)
	quit(EXIT_OK)