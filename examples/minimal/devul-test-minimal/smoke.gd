extends SceneTree
## Step 1's smoke test: writes one of every kind of value and quits. Run with
##   --headless --path <examples/minimal> -s res://smoke.gd -- --devul-results <file>

func _initialize() -> void:
	var results := DevulResults.from_args()
	if results.open_error != OK:
		quit(3)
		return

	results.begin_suite("smoke")
	results.begin_group("basics")
	results.write_check("smoke.basics.passes", "a passing check", true)
	results.write_check("smoke.basics.fails", "a failing check", false, "on purpose")
	results.write_measure("smoke.float", 0.1, {}, "m")
	results.write_measure("smoke.int", 42)
	results.write_measure("smoke.inf", INF)
	results.write_measure("smoke.nan", NAN)
	results.write_measure("smoke.vector", Vector3(1.5, -2.0, INF), {}, "m")
	results.write_measure("smoke.ladder.hit_rate", 0.389, {"aim_error": 0.25, "seed": 41}, "%")
	results.write_measure("smoke.duration", 12.5, {}, "ms", "", true)
	results.end_group(true)
	results.end_suite(true)
	results.finish(1)
	quit(1)