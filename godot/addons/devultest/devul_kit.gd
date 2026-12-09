class_name DevulKit extends RefCounted
## What a suite calls: check, measure, expect an error. Owns the run's writer and logger,
## derives check keys, prints the ok / FAIL lines, and decides whether a group completed.

const _Logger := preload("devul_logger.gd")
static var _words := RegEx.create_from_string("[a-z]+")

var results: DevulResults
## Everything that fails the run: failing checks, unexpected errors, the kit's own errors.
var failures := 0

var _logger
var _suite := ""
var _suite_complete := true
var _group := ""
var _group_broken := false
var _check_keys := {}          # key -> times used this run
var _measure_ids := {}         # key + sorted parameters -> true
var _expected: Array[Dictionary] = []   # {fragment, left}


static func from_args() -> DevulKit:
	var kit := DevulKit.new()
	kit.results = DevulResults.from_args()
	return kit


func start() -> void:
	_logger = _Logger.new()
	OS.add_logger(_logger)


func exit_code() -> int:
	return 0 if failures == 0 else 1


func finish(code: int) -> int:
	_drain()
	if not _group.is_empty():
		end_group(false)
	if not _suite.is_empty():
		end_suite()
	var final := maxi(code, exit_code())
	if _logger != null:
		OS.remove_logger(_logger)
		_logger = null
	results.finish(final)
	return final


func begin_suite(name: String) -> void:
	_drain()
	_suite = name
	_suite_complete = true
	results.begin_suite(name)


func end_suite() -> void:
	_drain()
	results.end_suite(_suite_complete)
	_suite = ""


func begin_group(name: String) -> void:
	_drain()
	_group = name
	_group_broken = false
	_expected.clear()
	print("%s: %s" % [_suite, name])
	results.begin_group(name)


## Whether the group completed: it said so, and no script error was seen while it ran. `why` says
## what stopped it, when the caller knows.
func end_group(completed: bool, why := "") -> bool:
	_drain()
	for e in _expected:
		if e.left > 0:
			check("an expected error occurred: '%s'" % e.fragment, false,
					"%d still expected when the group ended" % e.left)
	_expected.clear()
	var done := completed and not _group_broken
	if not done:
		check("the '%s' group ran to completion" % _group, false,
				why if not why.is_empty()
				else "a script error stopped it early - every assertion after that point never ran")
	_suite_complete = _suite_complete and done
	results.end_group(done)
	_group = ""
	return done


func check(label: String, ok: bool, detail := "", key := "") -> bool:
	_drain()
	var k := _check_key(label, key)
	if ok:
		print("  ok    %s" % label)
	else:
		failures += 1
		print("  FAIL  %s   %s" % [label, detail])
	results.write_check(k, label, ok, detail)
	return ok


func _check_key(label: String, explicit: String) -> String:
	var base := explicit
	if base.is_empty():
		var parts := PackedStringArray([_suite])
		if not _group.is_empty():
			parts.append(slug(_group))
		parts.append(slug(label))
		base = ".".join(parts)
	var used: int = _check_keys.get(base, 0)
	_check_keys[base] = used + 1
	if used == 0:
		return base
	if not explicit.is_empty():
		_kit_error("the check key '%s' was used twice" % base)
	return "%s_%d" % [base, used + 1]


## Lowercase letters only, joined by underscores: numbers, punctuation and spaces are gaps.
static func slug(text: String) -> String:
	var words := PackedStringArray()
	for m in _words.search_all(text.to_lower()):
		words.append(m.get_string())
	return "_".join(words) if not words.is_empty() else "check"


func measure(key: String, value: Variant, params := {}, unit := "", label := "",
		volatile := false) -> void:
	_drain()
	var full := "%s.%s" % [_suite, key]
	var identity := full + JSON.stringify(params, "", true)
	if _measure_ids.has(identity):
		_kit_error("the measurement '%s' %s was recorded twice" % [full, JSON.stringify(params)])
	_measure_ids[identity] = true
	results.write_measure(full, value, params, unit, label, volatile)


## Call before the code that raises it. Matched by a fragment of the message, within this group.
func expect_error(fragment: String, count := 1) -> void:
	_expected.append({"fragment": fragment, "left": count})


func event(type: String, message: String, data := {}) -> void:
	_drain()
	results.write_event(type, message, "suite", data)


func _kit_error(message: String) -> void:
	failures += 1
	print("  FAIL  devulTest: %s" % message)
	results.write_event("kit_error", message, "devultest")


func _drain() -> void:
	if _logger == null:
		return
	for entry: Dictionary in _logger.drain():
		var expected := _take_expected(entry.message)
		if not expected and entry.type == "script":
			if _group.is_empty():
				failures += 1
			else:
				_group_broken = true
		elif not expected and entry.type in ["error", "shader"]:
			failures += 1
		var engine_source := "%s:%d %s" % [entry.file, entry.line, entry.function]
		var source := engine_source
		if not entry.script_file.is_empty():
			source = "%s:%d %s" % [entry.script_file, entry.script_line, entry.script_function]
		results.write_event(entry.type, entry.message, source, {
			"expected": expected,
			"code": entry.code,
			"backtrace": entry.backtrace,
			"engine_source": engine_source,
		})


func _take_expected(message: String) -> bool:
	for e in _expected:
		if e.left > 0 and message.contains(e.fragment):
			e.left -= 1
			return true
	return false