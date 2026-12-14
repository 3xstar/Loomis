extends Node2D

@export var game_title: String
@export var checkpoint_index: int
@export var smoke_script: Script

@onready var player = $Player
@onready var platforms: Node2D = $Platforms
@onready var status: Label = $HUD/Status

var checkpoint_reached := false
var finished := false
var respawns := 0
var last_respawn_cause: String
var _restart_held := false
var _respawn_queued := false
var _run_serial := 0


func _ready() -> void:
	$HUD/Title.text = game_title
	$Checkpoint.body_entered.connect(_reached_checkpoint)
	$Finish.body_entered.connect(_reached_finish)
	for child in $Hazards.get_children():
		var hazard := child as Area2D
		hazard.body_entered.connect(_hit_hazard)
	_restart()
	if "--smoke-test" in OS.get_cmdline_user_args():
		call_deferred("_start_smoke")


func _physics_process(_delta: float) -> void:
	var restart_pressed := Input.is_action_pressed("restart")
	if restart_pressed and not _restart_held:
		_restart()
	_restart_held = restart_pressed
	if player.position.y > 580 or player.position.x < -36 or player.position.x > 996:
		_queue_respawn("fall")


func spawn_position() -> Vector2:
	if checkpoint_reached:
		return $Checkpoint/Spawn.global_position
	return $Start.global_position


func _restart() -> void:
	$CheckpointSound.stop()
	_run_serial += 1
	_respawn_queued = false
	checkpoint_reached = false
	finished = false
	respawns = 0
	last_respawn_cause = ""
	player.place_at(spawn_position())
	status.text = "Reach the checkpoint, then the finish."


func _reached_checkpoint(body: Node2D) -> void:
	if body != player or checkpoint_reached or finished or _respawn_queued:
		return
	checkpoint_reached = true
	status.text = "Checkpoint saved. Keep going!"
	# A headless game has no audio device. Still import the WAV, but only
	# start asynchronous playback in a graphical session.
	if DisplayServer.get_name() != "headless" and $CheckpointSound.stream != null:
		$CheckpointSound.play()


func _reached_finish(body: Node2D) -> void:
	if body != player or finished or _respawn_queued:
		return
	if not checkpoint_reached:
		status.text = "Find the checkpoint before finishing."
		return
	finished = true
	player.active = false
	status.text = "Course complete! Press R to play again."


func _hit_hazard(body: Node2D) -> void:
	if body == player:
		_queue_respawn("hazard")


func _queue_respawn(cause: String) -> void:
	if _respawn_queued or finished:
		return
	_respawn_queued = true
	_respawn.call_deferred(cause, _run_serial)


func _respawn(cause: String, run_serial: int) -> void:
	if run_serial != _run_serial:
		return
	_respawn_queued = false
	respawns += 1
	last_respawn_cause = cause
	player.place_at(spawn_position())
	status.text = "Back at checkpoint." if checkpoint_reached else "Try that jump again."


func _start_smoke() -> void:
	if smoke_script == null:
		get_tree().quit(1)
		return
	var tester = smoke_script.new()
	var passed: bool = await tester.run(self)
	tester = null
	$CheckpointSound.stop()
	$CheckpointSound.stream = null
	await get_tree().process_frame
	if passed:
		print("LOOMIS_PARKOUR_SMOKE_PASS")
	get_tree().quit.call_deferred(0 if passed else 1)
