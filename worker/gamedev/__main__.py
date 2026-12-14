import argparse
from pathlib import Path

from . import (
    GameSpecError, LocalModelError, build_godot_parkour, build_roblox_parkour, generate_godot_parkour,
)
from .generate import load_request_file
from .ollama_local import DEFAULT_OLLAMA_URL, DEFAULT_TIMEOUT


def main():
    parser = argparse.ArgumentParser(description="Build local parkour projects for Godot or Roblox Studio.")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="generate a new, editable project revision from GameSpec JSON")
    build.add_argument("--spec", type=Path, required=True, help="path to the GameSpec JSON file")
    build.add_argument("--output-root", type=Path, required=True, help="where to keep generated revisions")

    roblox = commands.add_parser("build-roblox", help="export a local Roblox Studio place from GameSpec JSON")
    roblox.add_argument("--spec", type=Path, required=True, help="path to the GameSpec JSON file")
    roblox.add_argument("--output-root", type=Path, required=True, help="where to keep generated revisions")

    generate = commands.add_parser("generate", help="create or revise a game with an installed local Ollama model")
    request = generate.add_mutually_exclusive_group(required=True)
    request.add_argument("--request", help="short brief or revision request")
    request.add_argument("--request-file", type=Path, help="UTF-8 file containing the brief or revision request")
    generate.add_argument("--output-root", type=Path, required=True, help="where to keep generated revisions")
    generate.add_argument("--model", required=True, help="installed local Ollama model name[:tag]")
    generate.add_argument("--game-id", help="stable lowercase ID, required for new games")
    generate.add_argument("--prior-spec", type=Path, help="source/game-spec.json from a previous revision")
    generate.add_argument("--background", type=Path, help="user-selected background PNG")
    generate.add_argument("--checkpoint-sound", type=Path, help="user-selected checkpoint PCM WAV")
    generate.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help="direct HTTP loopback address")
    generate.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="local Ollama time budget in seconds")

    args = parser.parse_args()
    try:
        if args.command == "build":
            project = build_godot_parkour(args.spec, args.output_root)
        elif args.command == "build-roblox":
            project = build_roblox_parkour(args.spec, args.output_root)
        else:
            brief = args.request if args.request_file is None else load_request_file(args.request_file)
            project = generate_godot_parkour(
                brief, args.output_root, model=args.model, game_id=args.game_id, prior_spec=args.prior_spec,
                background=args.background, checkpoint_sound=args.checkpoint_sound,
                ollama_url=args.ollama_url, timeout=args.timeout,
            )
    except (GameSpecError, LocalModelError, OSError) as exc:
        parser.exit(2, f"Loomis game build: {exc}\n")
    print(project)


if __name__ == "__main__":
    main()
