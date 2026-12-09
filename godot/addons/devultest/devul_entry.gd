class_name DevulEntry extends Node
## Where a devulTest run starts: devul_entry.tscn is the scene the runner launches. It makes the
## kit, prepares and adds the suite's fixture through the project's adapter, makes the suite and
## hands it the physics frames - or, with --devul-list, writes what every suite declares, and quits.
##
## The adapter is optional: a script the project names in devultest.toml, with any of
##     func physics_priority() -> int            this node's physics priority (default 0)
##     func before_fixture(root: Node) -> void   the fixture made, not yet in the tree
##     func after_fixture(root: Node) -> void    the fixture in the tree, and ready

const ARG_SUITE := "--devul-suite"
const ARG_FIXTURE := "--devul-fixture"
const ARG_ADAPTER := "--devul-adapter"
const ARG_LIST := "--devul-list"
const ARG_OUT := "--devul-out"
const EXIT_SETUP := 3
const LIST_FORMAT := 1
const DEFAULT_TIMEOUT := 60
const _Version := preload("devul_version.gd")

## Emitted in this node's own physics slot, every frame: what frame() waits for. The slot is the
## adapter's physics_priority(), so waiting code resumes where on_physics_frame runs.
signal physics_slot

## Physics frames since the suite began - what frame budgets count.
var frame_count := 0

var _kit: DevulKit
var _suite: DevulSuite
var _finished := false


func _ready() -> void:
	process_mode = Node.PROCESS_MODE_ALWAYS
	var args := _args()
	if args.has(ARG_LIST):
		get_tree().quit(_list(args[ARG_LIST], args.get(ARG_OUT, "")))
		return

	_kit = DevulKit.from_args()
	if _kit.results.open_error != OK:
		get_tree().quit(EXIT_SETUP)
		return
	_kit.start()

	var suite_path: String = args.get(ARG_SUITE, "")
	var script: GDScript = load(suite_path) if not suite_path.is_empty() else null
	if script == null or not _is_suite(script):
		push_error("devulTest: '%s' is not a suite" % suite_path)
		quit_run(EXIT_SETUP)
		return

	var adapter: Object = null
	var adapter_path: String = args.get(ARG_ADAPTER, "")
	if not adapter_path.is_empty():
		var adapter_script: GDScript = load(adapter_path)
		if adapter_script == null:
			push_error("devulTest: the adapter '%s' does not load" % adapter_path)
			quit_run(EXIT_SETUP)
			return
		adapter = adapter_script.new()
	if adapter != null and adapter.has_method("physics_priority"):
		process_physics_priority = adapter.physics_priority()

	_kit.begin_suite(suite_path.get_base_dir().get_file())

	var fixture: Node = null
	var fixture_path: String = args.get(ARG_FIXTURE, "")
	if not fixture_path.is_empty():
		var packed: PackedScene = load(fixture_path)
		if packed == null:
			push_error("devulTest: the fixture '%s' does not load" % fixture_path)
			quit_run(EXIT_SETUP)
			return
		fixture = packed.instantiate()
		# This node runs while the tree is paused; the fixture must not inherit that. Under the
		# root it would pause with the tree, so it does here.
		if fixture.process_mode == Node.PROCESS_MODE_INHERIT:
			fixture.process_mode = Node.PROCESS_MODE_PAUSABLE
		if adapter != null and adapter.has_method("before_fixture"):
			adapter.before_fixture(fixture)
		add_child(fixture)
		if adapter != null and adapter.has_method("after_fixture"):
			adapter.after_fixture(fixture)

	_suite = script.new(_kit, self, fixture)
	_suite.on_ready()


func _physics_process(_delta: float) -> void:
	if _suite == null or _suite.stopped:
		return
	frame_count += 1
	if _suite.overran(frame_count):
		return
	physics_slot.emit()


## A suite can hold something that holds it back - a group kept past its call keeps its suite.
## Releasing the suite as the tree lets go of this node breaks any such loop on every path out.
func _exit_tree() -> void:
	if _suite != null:
		_suite.release()
		_suite = null


## Ends the run once: the kit's end record, then the tree quits with the final code.
func quit_run(code: int) -> void:
	var final := code
	if _kit != null and not _finished:
		_finished = true
		final = _kit.finish(code)
	get_tree().quit(final)


## Every folder directly under `folder` holding a suite.gd: its name, path and declarations, or
## why it cannot be read. Returns the exit code - 0, or 3 when the folder or the output is unusable.
func _list(folder: String, out: String) -> int:
	var dir := DirAccess.open(folder)
	if dir == null or out.is_empty():
		push_error("devulTest: cannot list suites in '%s'" % folder)
		return EXIT_SETUP
	var names := dir.get_directories()
	names.sort()
	var suites: Array[Dictionary] = []
	for name in names:
		var path := folder.path_join(name).path_join("suite.gd")
		if not ResourceLoader.exists(path):
			continue
		var entry := {"name": name, "path": path}
		var script: GDScript = load(path)
		if script == null or not script.can_instantiate():
			entry["error"] = "does not load - see the errors above"
		elif not _is_suite(script):
			entry["error"] = "does not extend DevulSuite"
		else:
			var declared := script.get_script_constant_map()
			var tags: Variant = declared.get("TAGS", [])
			var timeout: Variant = declared.get("TIMEOUT", DEFAULT_TIMEOUT)
			var fixture: Variant = declared.get("FIXTURE", "")
			if typeof(tags) != TYPE_ARRAY or typeof(timeout) != TYPE_INT \
					or typeof(fixture) != TYPE_STRING:
				entry["error"] = "TAGS must be a list, TIMEOUT a whole number, FIXTURE a string"
			else:
				entry["tags"] = Array(tags).map(func(t: Variant) -> String: return str(t))
				entry["timeout"] = timeout
				entry["fixture"] = fixture
		suites.append(entry)
	var file := FileAccess.open(out, FileAccess.WRITE)
	if file == null:
		push_error("devulTest: cannot write the suite list to '%s'" % out)
		return EXIT_SETUP
	file.store_string(JSON.stringify(
			{"format": LIST_FORMAT, "kit": _Version.VERSION, "suites": suites}, "  "))
	return 0


static func _is_suite(script: Script) -> bool:
	var s := script
	while s != null:
		if s == DevulSuite:
			return true
		s = s.get_base_script()
	return false


## The kit's own arguments as name -> value; --devul-param and --devul-results are read where
## they are used.
static func _args() -> Dictionary:
	var out := {}
	var args := OS.get_cmdline_user_args()
	var i := 0
	while i < args.size():
		var a := args[i]
		if a == DevulSuite.PARAM or a == DevulResults.ARG:
			i += 2
			continue
		if a.begins_with("--devul-"):
			if a.contains("="):
				var parts := a.split("=", true, 1)
				out[parts[0]] = parts[1]
			elif i + 1 < args.size() and not args[i + 1].begins_with("--"):
				out[a] = args[i + 1]
				i += 1
			else:
				out[a] = ""
		i += 1
	return out