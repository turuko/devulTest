class_name DevulGroup extends RefCounted
## One group of a suite, in a file of its own. The suite makes it with run_group(), calls
## execute() once between the kit's group begin and end, then drops it. A group says it reached
## its end with done() on its last line; one a script error stops never gets there.

const EXIT_OK := 0
const EXIT_FAIL := 1

var suite: DevulSuite
var kit: DevulKit
var host: DevulEntry


func _init(owner_suite: DevulSuite) -> void:
	suite = owner_suite
	kit = owner_suite.kit
	host = owner_suite.host


## The group's body.
func execute() -> void:
	pass


## The group's last line: it ran to its end.
func done() -> void:
	suite.done()


## Waits one physics frame, resuming in the entry's own slot.
func frame() -> void:
	await suite.frame()


## Waits `count` physics frames.
func frames(count: int) -> void:
	await suite.frames(count)


func check(label: String, ok: bool, detail := "", key := "") -> bool:
	return suite.check(label, ok, detail, key)


func measure(key: String, value: Variant, params := {}, unit := "", label := "",
		volatile := false) -> void:
	suite.measure(key, value, params, unit, label, volatile)


func expect_error(fragment: String, count := 1) -> void:
	suite.expect_error(fragment, count)


func section(name: String) -> void:
	suite.section(name)


func end_section() -> void:
	suite.end_section()


func quit(code: int) -> void:
	suite.quit(code)