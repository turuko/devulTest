class_name DevulSuite extends RefCounted
## A suite: suite.gd in a folder named after it, under the project's suites path. It declares
## itself with constants that listing reads without running it - each optional:
##
##     const TAGS := ["fast"]       what selects it; default none
##     const TIMEOUT := 60          seconds before the runner stops it; default 60
##     const FIXTURE := "battle"    the scene it runs in, by its key in devultest.toml; default none
##
## The entry makes it once the fixture is in the tree and calls on_ready(). A suite or group that
## waits uses `await frame()`, and resumes in the entry's own physics slot - the adapter's priority.
## A group or section that waits is given a frame budget; the kit ends it by name if it is still
## open past it, and the run stops.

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
## Whether the open group reached its end - it says so with done() on its last line.
var group_completed := false

var _section_open := false
var _watched := ""
var _budget := 0
var _deadline := -1


func _init(run_kit: DevulKit, run_host: DevulEntry, run_fixture: Node) -> void:
	kit = run_kit
	host = run_host
	fixture = run_fixture


## Called once, after the fixture is in the tree and the suite has begun. It may wait.
func on_ready() -> void:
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


## Waits one physics frame, resuming in the entry's own slot.
func frame() -> void:
	await host.physics_slot


## Waits `count` physics frames.
func frames(count: int) -> void:
	for i in count:
		await host.physics_slot


## A section of a suite with no groups of its own: ends the open one and begins the next. One that
## waits gives a frame budget.
func section(name: String, max_frames := 0) -> void:
	end_section()
	kit.begin_group(name)
	_section_open = true
	_watch(name, max_frames)


func end_section() -> void:
	if _section_open:
		_unwatch()
		kit.end_group(true)
		_section_open = false


## Runs one group - a script whose execute() is its body, or a callable - between the kit's group
## begin and end, the end saying whether the body reached done(). Await it; a group that never
## waits still finishes in the same frame. One that waits gives a frame budget.
func run_group(name: String, group: Variant, max_frames := 0) -> void:
	kit.begin_group(name)
	group_completed = false
	_watch(name, max_frames)
	if typeof(group) == TYPE_CALLABLE:
		await (group as Callable).call()
	else:
		await (group as GDScript).new(self).execute()
	if stopped:
		return
	_unwatch()
	kit.end_group(group_completed)


## A body's last line: it ran to its end. A group in a file calls its own done(), which lands here.
func done() -> void:
	group_completed = true


## Ends the run: the kit writes its end record, and the tree quits with the larger of this code
## and the kit's own.
func quit(code: int) -> void:
	host.quit_run(code)


## Called by the entry on every frame, before anything resumes. True when a group or section that
## waits is still open past its budget: it is ended as not completed, by name, and the run stops.
func overran(frame_now: int) -> bool:
	if _deadline < 0 or frame_now <= _deadline:
		return false
	kit.end_group(false, "'%s' ran past its budget of %d frames - still waiting at frame %d"
			% [_watched, _budget, frame_now])
	_section_open = false
	_unwatch()
	stopped = true
	quit(EXIT_FAIL)
	return true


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


func _watch(name: String, max_frames: int) -> void:
	if max_frames > 0:
		_watched = name
		_budget = max_frames
		_deadline = host.frame_count + max_frames
	else:
		_unwatch()


func _unwatch() -> void:
	_watched = ""
	_budget = 0
	_deadline = -1