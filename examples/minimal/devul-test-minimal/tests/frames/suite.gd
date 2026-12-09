extends DevulSuite
## The kit's frame contract, which every waiting suite depends on: where waiting code resumes within
## a physics frame, how many frames a wait takes, and that awaiting what never waits costs no frame.

const TAGS := ["fast"]
const TIMEOUT := 30
const ORDER := "tree -100 slot -25 0"

## Writes its mark into the shared log on every physics frame, at its own priority.
class Marker extends Node:
	var mark := ""
	var into: Array[String] = []

	func _physics_process(_delta: float) -> void:
		into.append(mark)


var _log: Array[String] = []


func on_ready() -> void:
	host.process_physics_priority = -50
	var markers: Array[Node] = []
	for spec: Array in [["-100", -100], ["-25", -25], ["0", 0]]:
		var marker := Marker.new()
		marker.mark = spec[0]
		marker.into = _log
		marker.process_physics_priority = spec[1]
		host.add_child(marker)
		markers.append(marker)

	# Five frames: Godot's physics_frame and the kit's slot are each awaited once a frame. Read in
	# the fifth frame's slot, the first four are complete - the fifth has not reached -25 yet.
	section("order", 20)
	_wait_on_tree(5)
	for i in 5:
		await frame()
		_log.append("slot")
	var seen := _log.slice(0, 20)
	var frames_seen: Array[String] = []
	for f in 4:
		frames_seen.append(" ".join(seen.slice(f * 5, f * 5 + 5)))
	check("every frame logged all five, once each", seen.size() == 20 and seen.count("slot") == 4,
			" | ".join(frames_seen))
	check("Godot's physics_frame resumes first - before even the -100 node",
			frames_seen.all(func(f: String) -> bool: return f.begins_with("tree -100")),
			" | ".join(frames_seen))
	check("frame() resumes in the entry's slot - after -100, before -25 and 0",
			frames_seen.all(func(f: String) -> bool: return f == ORDER), " | ".join(frames_seen))
	for marker in markers:
		marker.queue_free()

	section("waits", 20)
	var before := Engine.get_physics_frames()
	await frame()
	check("frame() waits exactly one physics frame", Engine.get_physics_frames() - before == 1,
			"%d" % (Engine.get_physics_frames() - before))
	before = Engine.get_physics_frames()
	await frames(3)
	check("frames(3) waits exactly three", Engine.get_physics_frames() - before == 3,
			"%d" % (Engine.get_physics_frames() - before))
	before = Engine.get_physics_frames()
	await _never_waits()
	check("awaiting a function that never waits costs no frame",
			Engine.get_physics_frames() == before)
	end_section()

	before = Engine.get_physics_frames()
	await run_group("instant", preload("res://tests/frames/instant.gd"))
	check("awaiting a group that never waits costs no frame", Engine.get_physics_frames() == before)
	before = Engine.get_physics_frames()
	await run_group("waits", preload("res://tests/frames/waits.gd"), 10)
	check("a group that waits two frames takes two", Engine.get_physics_frames() - before == 2,
			"%d" % (Engine.get_physics_frames() - before))
	before = Engine.get_physics_frames()
	await run_group("callable", _two_frames, 10)
	check("a group given as a callable waits the same", Engine.get_physics_frames() - before == 2,
			"%d" % (Engine.get_physics_frames() - before))
	quit(EXIT_OK)


func _wait_on_tree(count: int) -> void:
	for i in count:
		await host.get_tree().physics_frame
		_log.append("tree")


func _never_waits() -> int:
	return 1


func _two_frames() -> void:
	await frames(2)
	check("a callable group resumes after waiting", true)
	done()