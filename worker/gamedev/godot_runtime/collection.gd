extends Node2D
## Edit the exported grid on the scene root: # wall, P spawn, C item, E exit.

@export var room_title: String
@export var grid: PackedStringArray
const CELL: int = 36
const ORIGIN: Vector2 = Vector2(120, 76)
const SPEED: float = 175.0
const FLOOR := Color("#172538")
const WALL := Color("#456176")
const CYAN := Color("#74e4de")
const GOLD := Color("#f7ca69")
var actor := CharacterBody2D.new()
var hud := Label.new()
var items: Dictionary = {}
var spawn := Vector2.ZERO
var finish := Vector2.ZERO
var total: int = 0
var completed: bool = false


func _ready() -> void:
	for y in range(grid.size()):
		for x in range(grid[y].length()):
			var center := ORIGIN + (Vector2(x, y) + Vector2(0.5, 0.5)) * CELL
			match grid[y][x]:
				"#":
					var wall := StaticBody2D.new()
					wall.position = center
					wall.add_child(_collider(Vector2(CELL, CELL)))
					add_child(wall)
				"P":
					spawn = center
				"E":
					finish = center
				"C":
					items[Vector2i(x, y)] = center
	total = items.size()
	actor.motion_mode = CharacterBody2D.MOTION_MODE_FLOATING
	actor.position = spawn
	actor.add_child(_collider(Vector2(18, 18)))
	add_child(actor)
	var canvas := CanvasLayer.new()
	add_child(canvas)
	hud.position = Vector2(120, 20)
	hud.size = Vector2(720, 42)
	hud.clip_text = true
	hud.add_theme_font_size_override("font_size", 21)
	canvas.add_child(hud)
	var controls := Label.new()
	controls.position = Vector2(120, 511)
	controls.text = "WASD / arrows   •   R: restart   •   Collect everything to unlock the exit"
	canvas.add_child(controls)
	_update_hud()


func _collider(size: Vector2) -> CollisionShape2D:
	var shape := RectangleShape2D.new()
	shape.size = size
	var collider := CollisionShape2D.new()
	collider.shape = shape
	return collider


func _physics_process(_delta: float) -> void:
	if Input.is_action_just_pressed("restart"):
		get_tree().reload_current_scene()
		return
	if not completed:
		actor.velocity = Input.get_vector("move_left", "move_right", "move_up", "move_down") * SPEED
		actor.move_and_slide()
		_check_goal()
	queue_redraw()


func _check_goal() -> void:
	for key in items.keys():
		if actor.position.distance_to(items[key]) < 22.0:
			items.erase(key)
			_update_hud()
	if items.is_empty() and not completed and actor.position.distance_to(finish) < 21.0:
		completed = true
		_update_hud()


func _update_hud() -> void:
	if completed:
		hud.text = "Room complete!  Press R to play again."
	else:
		hud.text = "%s   •   %s / %s" % [room_title, total - items.size(), total]


func _draw() -> void:
	draw_rect(Rect2(Vector2.ZERO, Vector2(960, 540)), Color("#0c1421"))
	for y in range(grid.size()):
		for x in range(grid[y].length()):
			var pos := ORIGIN + Vector2(x, y) * CELL
			var rect := Rect2(pos + Vector2.ONE, Vector2.ONE * (CELL - 2))
			draw_rect(rect, WALL if grid[y][x] == "#" else FLOOR)
	draw_circle(finish, 13.0, CYAN if items.is_empty() else Color("#76809a"), false, 3.0, true)
	for center in items.values():
		var marker := PackedVector2Array([center + Vector2(0, -9), center + Vector2(9, 0),
			center + Vector2(0, 9), center + Vector2(-9, 0)])
		draw_colored_polygon(marker, GOLD)
	draw_circle(actor.position, 10.0, CYAN, true, -1.0, true)
