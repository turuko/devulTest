extends DevulSuite
## The kit's own suite, run against this minimal project: every call that should pass.

const TAGS := ["fast"]
const TIMEOUT := 30


func on_ready() -> void:
	section("keys")
	check("held for 0.5 s fires 30 ticks after (t40: t70)", true)
	check("held for 0.25 s fires 15 ticks after (t40: t55)", true)
	check("an explicit key", true, "", "kit.keys.mine")
	measure("ladder.hit_rate", 0.611, {"aim_error": 0.0})
	measure("ladder.hit_rate", 0.389, {"aim_error": 0.25})
	section("errors")
	expect_error("expected on purpose")
	push_error("expected on purpose")
	push_warning("a warning on purpose")
	check("after the expected error", true)
	end_section()
	run_group("group", preload("res://tests/kit/group.gd"))
	check("a parameter falls back to its default", param("missing", 7) == 7)
	check("a parameter reads the command line", param("answer", 0) == 42)
	quit(EXIT_OK)