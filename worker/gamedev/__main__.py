import argparse
from pathlib import Path

from . import GameSpecError, build_godot_parkour


def main():
    parser = argparse.ArgumentParser(description="Build an offline Godot 2D parkour project.")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="generate a new, editable project revision")
    build.add_argument("--spec", type=Path, required=True, help="path to the GameSpec JSON file")
    build.add_argument("--output-root", type=Path, required=True, help="where to keep generated revisions")
    args = parser.parse_args()
    try:
        project = build_godot_parkour(args.spec, args.output_root)
    except (GameSpecError, OSError) as exc:
        parser.exit(2, f"Loomis game build: {exc}\n")
    print(project)


if __name__ == "__main__":
    main()
