extends CharacterBody2D

const SPEED := 300.0
const JUMP_SPEED := 445.0
const GRAVITY := 1100.0

var active := true
var _jump_held := false


func place_at(spawn: Vector2) -> void:
	global_position = spawn
	velocity = Vector2.ZERO
	active = true
	_jump_held = Input.is_action_pressed("jump")


func _physics_process(delta: float) -> void:
	if not active:
		return
	if not is_on_floor():
		velocity.y = minf(velocity.y + GRAVITY * delta, 1100.0)
	var jump_pressed := Input.is_action_pressed("jump")
	if jump_pressed and not _jump_held and is_on_floor():
		velocity.y = -JUMP_SPEED
	_jump_held = jump_pressed
	velocity.x = Input.get_axis("move_left", "move_right") * SPEED
	move_and_slide()
