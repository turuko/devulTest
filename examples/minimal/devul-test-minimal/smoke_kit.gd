extends SceneTree
## Step 2's smoke test: every case of the kit once.

func _initialize() -> void:
	var kit := DevulKit.from_args()
	if kit.results.open_error != OK:
		quit(3)
		return
	kit.start()
	kit.begin_suite("kit")

	kit.begin_group("keys")
	kit.check("held for 0.5 s fires 30 ticks after (t40: t70)", true)
	kit.check("held for 0.25 s fires 15 ticks after (t40: t55)", true)
	kit.check("an explicit key", true, "", "kit.keys.mine")
	kit.measure("ladder.hit_rate", 0.611, {"aim_error": 0.0})
	kit.measure("ladder.hit_rate", 0.389, {"aim_error": 0.25})
	kit.measure("ladder.hit_rate", 0.5, {"aim_error": 0.25})
	kit.end_group(true)

	kit.begin_group("errors")
	kit.expect_error("expected on purpose")
	push_error("expected on purpose")
	kit.expect_error("never happens")
	push_error("unexpected on purpose")
	push_warning("a warning on purpose")
	kit.check("after the errors", true)
	kit.end_group(true)

	kit.begin_group("broken")
	_breaks()
	kit.check("after the script error", true)
	kit.end_group(true)

	kit.end_suite()
	kit.finish(kit.exit_code())
	quit(kit.exit_code())


func _breaks() -> void:
	var nothing: Object = null
	nothing.call("anything")