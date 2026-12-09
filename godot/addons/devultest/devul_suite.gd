class_name DevulSuite extends RefCounted
## A suite: suite.gd in a folder named after it, under the project's suites path. It declares
## itself with constants that listing reads without running it - each optional:
##
##     const TAGS := ["fast"]       what selects it; default none
##     const TIMEOUT := 60          seconds before the runner stops it; default 60
##     const FIXTURE := "battle"    the scene it runs in, by its key in devultest.toml; default none
##
## The entry makes it once the fixture is in the tree, calls on_ready(), then on_physics_frame()
## on every physics frame until it stops. Everything it records goes through the kit.

const EXIT_OK := 0
const EXIT_FAIL := 1
const PARAM := "--devul-param"

var kit: DevulKit
## The node that hands the suite its frames - the way to the tree.
var host: DevulEntry
## The fixture's root, or null when the suite declares none.
var fixture: Node
## Set when the suite has finished; the entry stops handing it frames. quit() takes effect at the
## end of the frame, and a frame can hold more than one physics tick.
var stopped := false
## What the suite's groups share, for a suite whose groups share anything.
var shared: RefCounted
## Whether the open group reached its end - a group says so with done() on its last line.
var group_completed := false

var _section_open := false


func _init(run_kit: DevulKit, run_host: DevulEntry, run_fixture: Node) -> void:
	kit = run_kit
	host = run_host
	fixture = run_fixture


## Called once, after the fixture is in the tree and the suite has begun.
func on_ready() -> void:
	pass


## Called on every physics frame until the suite stops.
func on_physics_frame() -> void:
	pass


## Drops what the suite holds, so nothing it built outlives the run. Called by the entry as it
## leaves the tree; a suite that keeps more overrides it and calls super().
func release() -> void:
	shared = null


func check(label: String, ok: bool, detail := "", key := "") -> bool:
	return kit.check(label, ok, detail, key)


func measure(key: String, value: Variant, params := {}, unit := "", label := "",
		volatile := false) -> void:
	kit.measure(key, value, params, unit, label, volatile)


## Call before the code that raises it; matched by a fragment of the message, within the group.
func expect_error(fragment: String, count := 1) -> void:
	kit.expect_error(fragment, count)


## A section of a suite with no groups of its own: ends the open one and begins the next.
func section(name: String) -> void:
	end_section()
	kit.begin_group(name)
	_section_open = true


func end_section() -> void:
	if _section_open:
		kit.end_group(true)
		_section_open = false


## Runs one group from its own file: the kit's group begin, the body, and the end with whether
## the body reached done().
func run_group(name: String, group: GDScript) -> void:
	kit.begin_group(name)
	group_completed = false
	group.new(self).execute()
	kit.end_group(group_completed)


## Ends the run: the kit writes its end record, and the tree quits with the larger of this code
## and the kit's own.
func quit(code: int) -> void:
	host.quit_run(code)


## A value from the command line - --devul-param name=value - or the default, read as the
## default's type.
static func param(name: String, default: Variant) -> Variant:
	var prefix := name + "="
	var args := OS.get_cmdline_user_args()
	for i in args.size():
		var text := ""
		if args[i] == PARAM and i + 1 < args.size():
			text = args[i + 1]
		elif args[i].begins_with(PARAM + "="):
			text = args[i].substr(PARAM.length() + 1)
		if text.begins_with(prefix):
			var value := text.substr(prefix.length())
			match typeof(default):
				TYPE_INT:
					return value.to_int()
				TYPE_FLOAT:
					return value.to_float()
				TYPE_BOOL:
					return value in ["true", "1", "yes"]
				_:
					return value
	return default