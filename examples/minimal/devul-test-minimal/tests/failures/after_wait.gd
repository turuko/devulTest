extends DevulGroup


func execute() -> void:
	await frame()
	var nothing: Object = null
	nothing.call("anything")      # a script error after a wait
	done()