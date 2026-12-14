extends RefCounted

# This harness drives the same input and collision code a person uses to play.
# It never teleports the player, awards a checkpoint or sets the finish state.
const TOLERANCE := 5.2
const STEP_X := 5.0
const HALF_W := 12.0
const HALF_H := 16.0

var _game
var _tree: SceneTree
var _player: CharacterBody2D


func run(game: Node2D) -> bool:
	_game = game
	_tree = game.get_tree()
	_player = game.get_node("Player")
	var count: int = _game.platforms.get_child_count()
	var checkpoint: int = _game.checkpoint_index
	var start := _player.position
	if not (await _wait_for(func() -> bool: return _player.is_on_floor())):
		return _fail("player did not settle on the start platform")
	for index in range(1, checkpoint + 1):
		if not (await _cross(index, false)):
			return _fail("could not jump to platform %d" % index)
	if not (await _wait_for(func() -> bool: return _game.checkpoint_reached)):
		return _fail("checkpoint area did not save progress")
	var before := _bounds(checkpoint - 1)
	var saved := _bounds(checkpoint)
	var gap := (before.end.x + saved.position.x) / 2.0
	if not (await _walk_to(gap)):
		return _fail("could not reach the pit adjacent to the checkpoint")
	if not (await _wait_for(func() -> bool: return _game.respawns > 0, 130)):
		return _fail("falling into the pit did not respawn the player")
	if not _game.checkpoint_reached or absf(_player.position.x - saved.get_center().x) > TOLERANCE:
		return _fail("respawn did not return to the saved checkpoint")
	var cause: String = _game.last_respawn_cause
	if not (await _wait_for(func() -> bool: return _player.is_on_floor())):
		return _fail("player did not settle after respawning")
	for index in range(checkpoint + 1, count):
		if not (await _cross(index, index == count - 1)):
			return _fail("could not jump to platform %d after respawn" % index)
	if not (await _wait_for(func() -> bool: return _game.finished)):
		return _fail("finish area did not complete the run")
	Input.action_press("restart")
	await _tree.physics_frame
	await _tree.physics_frame
	Input.action_release("restart")
	if not (await _wait_for(func() -> bool:
		return not _game.finished and not _game.checkpoint_reached and _player.is_on_floor())):
		return _fail("restart did not reset the win and checkpoint")
	if _player.position.distance_to(start) > 4.0 or _game.respawns != 0:
		return _fail("restart did not restore the starting position")
	print("checkpoint=passed respawn=%s finish=passed restart=passed" % cause)
	return true


func _bounds(index: int) -> Rect2:
	var platform: StaticBody2D = _game.platforms.get_child(index)
	var collision := platform.get_node("Collision") as CollisionShape2D
	var size := (collision.shape as RectangleShape2D).size
	return Rect2(platform.position + collision.position - size / 2.0, size)


func _cross(index: int, last: bool) -> bool:
	var start := _bounds(index - 1)
	var target := _bounds(index)
	if not (await _walk_to(start.end.x - 12.0)) or not _player.is_on_floor():
		return false
	var deaths: int = _game.respawns
	Input.action_press("jump")
	for frame in range(105):
		# When the rise is tight, let the player's feet clear the platform lip
		# before steering into its side. A long jump starts steering sooner.
		var block := (_player.position.x + HALF_W + STEP_X >= target.position.x
			and _player.position.y + HALF_H > target.position.y - 0.1
			and _player.velocity.y < 0.0)
		var distance := target.get_center().x - _player.position.x
		_steer(0.0 if block else distance)
		await _tree.physics_frame
		Input.action_release("jump")
		if _game.respawns != deaths:
			break
		if last and _game.finished:
			_steer(0.0)
			return true
		if absf(target.get_center().x - _player.position.x) <= TOLERANCE and _player.is_on_floor():
			_steer(0.0)
			return true
	_steer(0.0)
	return false


func _walk_to(x: float) -> bool:
	for frame in range(195):
		var distance := x - _player.position.x
		if absf(distance) <= TOLERANCE:
			_steer(0.0)
			return true
		_steer(distance)
		await _tree.physics_frame
	_steer(0.0)
	return false


func _steer(distance: float) -> void:
	if distance > TOLERANCE:
		Input.action_release("move_left")
		Input.action_press("move_right")
	elif distance < -TOLERANCE:
		Input.action_release("move_right")
		Input.action_press("move_left")
	else:
		Input.action_release("move_left")
		Input.action_release("move_right")


func _wait_for(check: Callable, frames := 75) -> bool:
	for frame in range(frames):
		if check.call():
			return true
		await _tree.physics_frame
	return false


func _fail(reason: String) -> bool:
	_steer(0.0)
	Input.action_release("jump")
	Input.action_release("restart")
	push_error("LOOMIS_PARKOUR_SMOKE_FAIL: " + reason)
	return false
