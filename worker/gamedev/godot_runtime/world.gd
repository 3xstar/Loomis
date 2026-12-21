extends Node3D
## Level coordinates use 40 pixels per world unit. Grid cells are one unit.
@export var game_title: String
@export var grid: PackedStringArray
@export var blocks: PackedInt32Array
@export var platform_count: int
@export var checkpoint: int
var actor := CharacterBody3D.new()
var hud := Label.new()
var spawn := Vector3.ZERO
var saved := false
var won := false
var gems: Array[MeshInstance3D] = []
var hazards: Array[AABB] = []
var exit: MeshInstance3D
var total := 0


func _box(pos: Vector3, size: Vector3, tint: Color, solid := false) -> MeshInstance3D:
	var part := MeshInstance3D.new()
	var box := BoxMesh.new()
	box.size = size
	var paint := StandardMaterial3D.new()
	paint.albedo_color = tint
	box.material = paint
	part.mesh = box
	part.position = pos
	add_child(part)
	if solid:
		var body := StaticBody3D.new()
		part.add_child(body)
		_collider(body, size)
	return part


func _collider(body: PhysicsBody3D, size: Vector3) -> void:
	var hit := CollisionShape3D.new()
	var shape := BoxShape3D.new()
	shape.size = size
	hit.shape = shape
	body.add_child(hit)


func _ready() -> void:
	var room := not grid.is_empty()
	var view := Camera3D.new()
	view.projection = Camera3D.PROJECTION_ORTHOGONAL
	view.size = 13.5
	view.rotation_degrees = Vector3(-57, 0, 0) if room else Vector3(-23, 9, 0)
	view.position = view.basis.z * 28.0 + (Vector3.ZERO if room else Vector3.DOWN)
	var env := Environment.new()
	env.background_mode = Environment.BG_COLOR
	env.background_color = Color("#0c1528")
	env.ambient_light_source = Environment.AMBIENT_SOURCE_COLOR
	env.ambient_light_color = Color("#8a99bc")
	view.environment = env
	add_child(view)
	if has_node("Backdrop"):
		var backdrop: Sprite3D = $Backdrop
		backdrop.rotation = view.rotation
		backdrop.position = view.position - view.basis.z * 52
		backdrop.pixel_size = maxf(24.0 / backdrop.texture.get_width(), 13.5 / backdrop.texture.get_height())
		backdrop.modulate = Color(0.4, 0.4, 0.4)
	var sun := DirectionalLight3D.new()
	sun.rotation_degrees = Vector3(-48, -28, 0)
	add_child(sun)
	if room:
		_room()
	else:
		_course()
	add_child(actor)
	_collider(actor, Vector3(0.5, 0.7, 0.5))
	var avatar := _box(Vector3.ZERO, Vector3(0.5, 0.7, 0.5), Color.WHITE)
	avatar.reparent(actor, false)
	var visor := _box(Vector3(0, 0.08, 0.25), Vector3(0.4, 0.18, 0.05), Color("#173554"))
	visor.reparent(actor, false)
	actor.position = spawn
	var canvas := CanvasLayer.new()
	add_child(canvas)
	hud.position = Vector2(24, 12)
	hud.size = Vector2(912, 36)
	hud.clip_text = true
	hud.add_theme_font_size_override("font_size", 20)
	canvas.add_child(hud)
	var controls := Label.new()
	controls.position = Vector2(24, 508)
	controls.text = "WASD / arrows    •    R: restart    •    " + ("Collect all gems and reach the gate" if room else "Space: jump")
	canvas.add_child(controls)
	_status()


func _room() -> void:
	_box(Vector3(0, -0.2, 0), Vector3(20, 0.4, 12), Color("#243550"), true)
	for y in range(grid.size()):
		for x in range(grid[y].length()):
			var p := Vector3(x - 9.5, 0.35, y - 5.5)
			match grid[y][x]:
				"#": _box(p, Vector3(1, 0.7, 1), Color("#527ba5"), true)
				"P": spawn = p
				"E": exit = _box(p - Vector3.UP * 0.3, Vector3(0.8, 0.1, 0.8), Color("#ff4868"))
				"C": gems.append(_box(p, Vector3.ONE * 0.4, Color("#ffbf35")))
	total = gems.size()


func _course() -> void:
	for i in range(blocks.size() / 4):
		var k := i * 4
		var w := blocks[k+2] / 40.0
		var h := blocks[k+3] / 40.0
		var top := Vector3((blocks[k] - 480) / 40.0 + w / 2, (270 - blocks[k+1]) / 40.0, 0)
		if i == 0:
			spawn = top + Vector3.UP * 0.4
		if i >= platform_count:
			hazards.append(AABB(top - Vector3(w / 2, h, 1.5), Vector3(w, h, 3)))
			_box(top - Vector3.UP * h / 2, Vector3(w,h,3), Color("#dc375f"))
			continue
		var platform := _box(top - Vector3.UP * h / 2, Vector3(w,h,3), Color("#354976"), true)
		platform.set_meta("index", i)
		var tint := Color("#44ceff")
		if i == checkpoint or i == platform_count - 1:
			tint = Color("#3bffb3") if i == checkpoint else Color("#ffbd37")
			_box(top + Vector3(0, 0.6, -1), Vector3(0.08, 1.2, 0.08), Color.WHITE)
			_box(top + Vector3(0.3, 1, -1), Vector3(0.6, 0.35, 0.08), tint)
		_box(top - Vector3.UP * 0.03, Vector3(w+0.01, 0.08, 3.01), tint)


func _status() -> void:
	var state := "Checkpoint saved" if saved else "Reach the green flag"
	if not grid.is_empty():
		state = "Gems  %d / %d" % [total - gems.size(), total]
	if won:
		state = "Level complete!   R to play again"
	hud.text = state + "     •     " + game_title


func _physics_process(delta: float) -> void:
	if Input.is_action_just_pressed("restart"):
		get_tree().reload_current_scene()
		return
	if won:
		return
	var motion := Input.get_vector("move_left", "move_right", "move_up", "move_down")
	actor.velocity.x = motion.x * 7.5
	actor.velocity.z = motion.y * 5.0
	actor.velocity.y -= 30.0 * delta
	if grid.is_empty() and Input.is_action_just_pressed("jump") and actor.is_on_floor():
		actor.velocity.y = 13.25
	actor.move_and_slide()
	if not grid.is_empty():
		for gem in gems.duplicate():
			gem.rotate_y(delta * 2)
			if actor.position.distance_to(gem.position) < 0.57:
				gems.erase(gem)
				gem.queue_free()
				_status()
				if gems.is_empty():
					exit.mesh.material.albedo_color = Color("#3bffb3")
		if gems.is_empty() and actor.position.distance_to(exit.position) < 0.62:
			won = true
			_status()
		return
	var bounds := AABB(actor.position - Vector3(0.25, 0.35, 0.25), Vector3(0.5, 0.7, 0.5))
	if actor.position.y < -7.5 or absf(actor.position.z) > 1.8 or hazards.any(bounds.intersects):
		actor.position = spawn
		actor.velocity = Vector3.ZERO
		return
	for i in range(actor.get_slide_collision_count()):
		var contact := actor.get_slide_collision(i)
		if contact.get_normal().y < 0.9:
			continue
		var part: MeshInstance3D = contact.get_collider().get_parent()
		var index: int = part.get_meta("index")
		if index == checkpoint and not saved:
			spawn = part.position + Vector3.UP * (part.mesh.size.y / 2 + 0.4)
			saved = true
			if has_node("CheckpointSound"):
				$CheckpointSound.play()
			_status()
		if index == platform_count - 1 and saved:
			won = true
			_status()
