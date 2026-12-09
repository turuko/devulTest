extends DevulGroup


func execute() -> void:
	var nothing: Object = null
	nothing.call("anything")      # a script error: the group never reaches done()
	done()