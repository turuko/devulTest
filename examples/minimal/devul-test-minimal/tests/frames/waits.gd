extends DevulGroup


func execute() -> void:
	await frames(2)
	check("a group resumes after waiting", true)
	done()