import json
import os
import re

from .api_adapter import ApiAgent
from .cli_adapter import CliAgent

CLI_PROVIDERS = {"codex", "cli", "opencode", "qwen", "claude"}


def cli_environment(provider, model, settings):
    key = settings.get("api_key") or settings.get("apiKey") or ""
    key = re.sub(r"^(?:Bearer\s+)+", "", key.strip(), flags=re.IGNORECASE)
    url = (settings.get("base_url") or settings.get("baseUrl") or "").strip()
    if not (key or url):
        return None

    environment = os.environ.copy()
    if provider == "opencode":
        name, separator, _ = model.partition("/")
        if not separator:
            raise ValueError("Use an OpenCode model in provider/model format with a preset key or URL")
        config = json.loads(environment.get("OPENCODE_CONFIG_CONTENT") or "{}")
        options = config.setdefault("provider", {}).setdefault(name, {}).setdefault("options", {})
        if key:
            options["apiKey"] = key
        if url:
            options["baseURL"] = url
        environment["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
    elif provider == "codex":
        if key:
            environment["OPENAI_API_KEY"] = key
            environment["CODEX_API_KEY"] = key
        if url:
            environment["OPENAI_BASE_URL"] = url
    elif provider == "claude":
        if key:
            environment.pop("ANTHROPIC_AUTH_TOKEN", None)
            environment["ANTHROPIC_API_KEY"] = key
        if url:
            environment["ANTHROPIC_BASE_URL"] = url
    return environment


def build_agent(provider, model, settings, approval=None, *, instruction="", images=(), max_tokens=None,
                verification_command=None, tool_path_source=None):
    provider = provider.lower()
    if provider == "codex":
        return CliAgent(
            settings.get("command", "codex exec --json --sandbox workspace-write -"),
            settings.get("question_command", "codex exec --json --skip-git-repo-check --sandbox read-only -"),
            approval, instruction=instruction, images=images, image_input=True,
            environment=cli_environment(provider, model, settings),
        )
    if provider in CLI_PROVIDERS:
        command = settings.get("command", model)
        question = settings.get("question_command")
        if provider == "claude" and command == "claude -p":
            command += " --permission-mode acceptEdits"
        if provider == "claude":
            question = question or 'claude -p --no-session-persistence --tools ""'
        if provider == "opencode":
            question = question or "opencode run --agent plan --archived"
        if provider in {"claude", "opencode"} and model.lower() != provider and re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9._/-]*", model
        ):
            if command in {"claude -p --permission-mode acceptEdits", "opencode run"}:
                command += f" --model {model}"
            if not settings.get("question_command"):
                question += f" --model {model}"
        return CliAgent(command, question, approval,
                        instruction=instruction, images=images, environment=cli_environment(provider, model, settings))
    return ApiAgent.from_config(model, settings, provider=provider, instruction=instruction, images=images, max_tokens=max_tokens,
                                verification_command=verification_command or settings.get("verification_command"),
                                tool_path_source=tool_path_source, approval=approval)
