extends Logger
## Catches errors and warnings for DevulKit. Godot may call a logger from any thread, so this
## only queues what it hears; the kit writes the queue out on the main thread. It must never
## print - printing from inside a logger calls the logger again.

const _TYPES := {
	ERROR_TYPE_ERROR: "error",
	ERROR_TYPE_WARNING: "warning",
	ERROR_TYPE_SCRIPT: "script",
	ERROR_TYPE_SHADER: "shader",
}

var _mutex := Mutex.new()
var _queue: Array[Dictionary] = []


func _log_error(function: String, file: String, line: int, code: String, rationale: String,
		_editor_notify: bool, error_type: int, script_backtraces: Array[ScriptBacktrace]) -> void:
	var traces := PackedStringArray()
	var script_file := ""
	var script_line := 0
	var script_function := ""
	for trace in script_backtraces:
		if trace.is_empty():
			continue
		traces.append(trace.format())
		if script_file.is_empty():
			script_file = trace.get_frame_file(0)
			script_line = trace.get_frame_line(0)
			script_function = trace.get_frame_function(0)
	var entry := {
		"type": _TYPES.get(error_type, "error"),
		"message": rationale if not rationale.is_empty() else code,
		"code": code,
		"function": function,
		"file": file,
		"line": line,
		"backtrace": "\n".join(traces),
		"script_file": script_file,
		"script_line": script_line,
		"script_function": script_function,
	}
	_mutex.lock()
	_queue.append(entry)
	_mutex.unlock()


func _log_message(_message: String, _error: bool) -> void:
	pass


## Everything heard since the last drain, oldest first. Main thread only.
func drain() -> Array[Dictionary]:
	_mutex.lock()
	var out := _queue
	_queue = []
	_mutex.unlock()
	return out