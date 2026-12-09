extends DevulGroup


func execute() -> void:
	check("a group that never waits runs", true)
	done()