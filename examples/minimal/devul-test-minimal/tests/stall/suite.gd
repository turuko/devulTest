extends DevulSuite
## Stalls on purpose: a group waits for far longer than its budget. The kit must end it by name and
## stop the run in a handful of frames - long before the runner's timeout.

const TAGS := ["fails"]
const TIMEOUT := 30


func on_ready() -> void:
	await run_group("never", _never, 5)
	check("this line is never reached", false)
	quit(EXIT_OK)


func _never() -> void:
	await frames(100000)
	done()