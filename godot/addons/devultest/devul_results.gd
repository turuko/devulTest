class_name DevulResults extends RefCounted
## Writes one run's records as JSON Lines: one record a line, flushed as it is written,
## so a crash still leaves everything up to it. Created from the command line; without
## --devul-results it is never opened, and every call does nothing.

const FORMAT := 1
const _Version := preload("devul_version.gd")
const ARG := "--devul-results"

var open_error: Error = OK

var _file: FileAccess
var _path := ""
var _open := false
var _broken := false
var _finished := false
var _seq := 0
var _suite := ""
var _group := ""
var _records := 0
var _checks := 0
var _failures := 0


static func from_args() -> DevulResults:
	var results := DevulResults.new()
	var args := OS.get_cmdline_user_args()
	var path := ""
	for i in args.size():
		if args[i] == ARG and i + 1 < args.size():
			path = args[i + 1]
		elif args[i].begins_with(ARG + "="):
			path = args[i].substr(ARG.length() + 1)
	if not path.is_empty():
		results.open_error = results.open(path)
	return results


func open(path: String) -> Error:
	_file = FileAccess.open(path, FileAccess.WRITE)
	if _file == null:
		var error := FileAccess.get_open_error()
		push_error("devulTest: cannot write results to '%s' (%s)" % [path, error_string(error)])
		return error
	_path = path
	_open = true
	var version := Engine.get_version_info()
	_write({
		"kind": "header",
		"format": FORMAT,
		"kit": _Version.VERSION,
		"godot": version.string,
		"godot_hash": version.hash,
		"platform": OS.get_name(),
		"args": OS.get_cmdline_args(),
		"user_args": OS.get_cmdline_user_args(),
		"started": Time.get_datetime_string_from_system(true) + "Z",
		"pid": OS.get_process_id(),
	})
	return OK


func begin_suite(name: String) -> void:
	_suite = name
	_write({"kind": "suite_begin", "t_ms": Time.get_ticks_msec()})

func end_suite(completed: bool) -> void:
	_write({"kind": "suite_end", "completed": completed, "t_ms": Time.get_ticks_msec()})
	_suite = ""

func begin_group(name: String) -> void:
	_group = name
	_write({"kind": "group_begin", "t_ms": Time.get_ticks_msec()})

func end_group(completed: bool) -> void:
	_write({"kind": "group_end", "completed": completed, "t_ms": Time.get_ticks_msec()})
	_group = ""


func write_check(key: String, label: String, ok: bool, detail := "") -> void:
	if not _open:
		return
	_checks += 1
	if not ok:
		_failures += 1
	_write({"kind": "check", "key": key, "label": label, "ok": ok, "detail": detail})

func write_measure(key: String, value: Variant, params := {}, unit := "", label := "",
		volatile := false) -> void:
	_write({"kind": "measure", "key": key, "value": value, "params": params, "unit": unit,
			"label": label, "volatile": volatile})

func write_event(type: String, message: String, source := "", data := {}) -> void:
	_write({"kind": "event", "type": type, "message": message, "source": source, "data": data})

func write_artifact(key: String, path: String, type: String, hash := "") -> void:
	_write({"kind": "artifact", "key": key, "path": path, "type": type, "hash": hash})


func _write(record: Dictionary) -> void:
	if not _open or _broken:
		return
	record["seq"] = _seq
	record["suite"] = _suite
	record["group"] = _group
	var line := JSON.stringify(_clean(record), "", true, true)
	if not _file.store_line(line):
		_broken = true
		push_error("devulTest: writing to '%s' failed (%s) - the run's file stops here"
				% [_path, error_string(_file.get_error())])
		return
	_file.flush()
	_seq += 1
	_records += 1


static func _clean(value: Variant) -> Variant:
	match typeof(value):
		TYPE_NIL, TYPE_BOOL, TYPE_INT, TYPE_STRING:
			return value
		TYPE_FLOAT:
			if is_nan(value):
				return "nan"
			if is_inf(value):
				return "inf" if value > 0.0 else "-inf"
			return value
		TYPE_STRING_NAME, TYPE_NODE_PATH:
			return str(value)
		TYPE_VECTOR2, TYPE_VECTOR2I:
			return _clean([value.x, value.y])
		TYPE_VECTOR3, TYPE_VECTOR3I:
			return _clean([value.x, value.y, value.z])
		TYPE_VECTOR4, TYPE_VECTOR4I, TYPE_QUATERNION:
			return _clean([value.x, value.y, value.z, value.w])
		TYPE_COLOR:
			return _clean([value.r, value.g, value.b, value.a])
		TYPE_ARRAY, TYPE_PACKED_INT32_ARRAY, TYPE_PACKED_INT64_ARRAY, \
		TYPE_PACKED_FLOAT32_ARRAY, TYPE_PACKED_FLOAT64_ARRAY, TYPE_PACKED_STRING_ARRAY, \
		TYPE_PACKED_VECTOR2_ARRAY, TYPE_PACKED_VECTOR3_ARRAY, TYPE_PACKED_VECTOR4_ARRAY, \
		TYPE_PACKED_COLOR_ARRAY:
			var out := []
			for item in value:
				out.append(_clean(item))
			return out
		TYPE_DICTIONARY:
			var out := {}
			for k in value:
				out[str(k)] = _clean(value[k])
			return out
	return str(value)


func finish(exit_code: int) -> void:
	if not _open or _finished:
		return
	_finished = true
	_write({"kind": "end", "exit": exit_code, "checks": _checks, "failures": _failures,
			"records": _records})
	_file.close()
	_open = false