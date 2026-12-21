## Loomis Desktop 1.2.0 Beta 2 for Windows x64

1. For testing, extract the complete `Loomis-v1.2.0-beta.2-win64-portable.zip` build into a new folder. Back up your work and keep your previous installation intact.
2. Run `Loomis\Loomis.exe`. Python is bundled. Microsoft Edge WebView2 Runtime is required. Sign in and check the connection to your selected model. Online services require network access.
3. Start a project in an empty folder. The packaged beta stores local data in `%LOCALAPPDATA%\Loomis-Beta` without migrating an existing profile. Manually selected folders and online account data may still be shared.

Install the matching .NET SDK for WPF. Approve builds only for trusted projects. MSBuild can execute code and download packages even when building a copy. If asked to verify SQL, try the scripts on a separate test database. Choose **SQL verified** only after successful testing or **Later** to pause.

Agent commands use tools installed on the host. A Windows PyInstaller smoke build with the installer’s audio options loaded NumPy, CTranslate2 and faster-whisper and processed test audio. This check did not exercise microphone capture or end-to-end transcription in the release. Transcription requires access to the model (`WHISPER_MODEL`, default `base`) on first use or a cached copy.

English | [Русский](README.ru.md)

<p align="center"><img src="desktop/ui/favicon.png" width="96" height="96" alt="Loomis logo"></p>
<h1 align="center">Loomis</h1>
<p align="center"><strong>Turn project requirements into reviewed changes in Git.</strong></p>

Loomis is a local workspace for managing software projects and AI development agents. Collect requirements in Desktop or Telegram, approve the plan, and follow progress and logs in real time.

## Automatic recovery

If connectivity drops during agent work, Loomis restores the current step's Git checkpoint and retries when the connection returns. Paused work stays paused. Closing the Desktop window during active work requires confirmation. When the embedded backend starts again, it resumes interrupted projects. Recovery notices appear in project chat and are sent to the linked Telegram account.

For installations that use the shared relay, deploy the updated `relay_server` to enable Telegram recovery notices.

## Features

- **Requirements and plans in the database.** Collect requirements from text, documents, and images in Desktop or Telegram. The bot also accepts voice notes. Loomis stores requirements and plans in its database, keeping the Git worktree focused on project files.
- **Two-column Desktop workspace.** The IDE layout brings together team and direct chats, terminals, and project controls. An interactive 3D lighter appears on the dashboard and completion screen.
- **Project stages.** Requirements → Plan discussion → Development → Final / Git. You can request plan revisions before approval. After the last development step, the project enters Pending review (`review_pending`). You can approve the result to close the project or request further work.
- **Git workflow.** Loomis creates rollback checkpoints and writes past-tense commit messages without model names. You can configure when commits are pushed to GitHub.
- **Telegram.** Use the bot connected to the server running the project for live controls and approvals.
- **Model Hub and execution.** Connect CLI and OpenAI-compatible model presets, track reported token usage, set deadlines, and configure handoffs when an agent fails. Loomis supports remote workers.
- **Language.** Choose Russian or English in Desktop under **Settings → Language** or in Telegram under **Account settings → Language**. Both clients use the same account preference.

## Architecture

```mermaid
flowchart LR
    Desktop["Liquid Glass Desktop<br/>pywebview + JavaScript"] <-->|HTTP / WebSocket| API["FastAPI"]
    Telegram["Telegram bot<br/>Aiogram 3"] <--> API
    API --> ORM["Async SQLAlchemy"]
    ORM --> DB[("SQLite by default")]
    API <--> Core["Orchestrator"]
    Core <--> Worker["Local adapters / remote workers"]
    Worker --> Agents["CLI / OpenAI-compatible API"]
```

The backend lives in `backend/`, executor adapters and Git operations in `worker/`, and the Desktop client in `desktop/`. Loomis stores project worktrees in `workspaces/` by default.

## Quick start on Windows

From the repository root in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
python -m desktop.app
```

Desktop always starts its own loopback API on the first free port from 8000. It does not poll Telegram. For a standalone browser UI and API, run `python -m backend.main` instead (default `http://127.0.0.1:8000`). Set `BOT_TOKEN` and enable `RELAY_ENABLE_BOT_POLLING` for incoming Telegram updates. Run only one poller per token. Set `GITHUB_CLIENT_ID` for GitHub Device Flow. Loomis generates a signing key unless you set `SECRET_KEY`.

From source, SQLite defaults to `./loomis.db` in the working directory. Keys and default workspaces use the repository root or `LOOMIS_DATA_DIR`. Set `DATABASE_URL` separately to move the database. The Desktop profile uses `~/.loomis`.

## Project sync and recovery from backup

Linked Desktop accounts periodically compare project and team revisions with the relay and request an exchange after edits. New peers transfer changed snapshots, including text requirements, plans, status and deletions. A gap triggers a full exchange. Older peers use full snapshots. The model library syncs separately. Refreshing the list reads local metadata. Opening a project checks its folder.

Files, Git history, live chat, logs, jobs and approvals stay on the executing instance. Connect there for WebSocket events. Metadata polling cannot replay those events or restore a workspace. An unlinked Desktop can run projects locally.

1. Pause work and stop all instances writing to the data. Back up the database, `.secret_key`, `.github-token-key`, `.env`, uploads and all project folders together, including hidden `.git` and `.loomis` directories. Use a consistent database backup for an external database.
2. With services stopped, preserve the current state separately. Restore the matching keys, configuration, database and folders from one backup. Check paths and permissions before starting.
3. Start one instance first. Open each project, rebind any moved folder and check the plan, Git HEAD and pending work before resuming or reconnecting other clients. A synced deletion takes precedence over an older live copy.

## Run in Docker

Copy `.env.example` to `.env`. Set `RELAY_SECRET` to a long random value and set `BOT_TOKEN` to enable Telegram. Configure Brevo or SMTP in `.env` for email. If the bot is already running elsewhere, stop that instance before starting Compose. When upgrading from the two-container setup, stop and remove the old loomis-relay container first with `docker compose rm -sf loomis-relay` using the previous Compose file. This releases port 8787 and stops the previous poller.

```sh
docker compose up -d --build
docker compose ps
docker compose logs -f loomis-server
docker compose down
```

One loomis-server process owns the API on port 8000, Telegram polling, and the relay on port 8787. The loomis-relay network alias keeps the tunnel on the relay listener. Both worker endpoints use the same pool. Point remote workers at `ws://<host>:8000/ws/workers` or the corresponding public `wss://` URL.

The Dockerfile alone starts `backend.main`. Compose selects `relay_server.combined` and enables Telegram polling when a token is configured. The image attempts to install Codex, Claude Code and OpenCode. Check the build logs for optional CLI availability.

Compose mounts `./data` at `/app/data` (default database `/app/data/loomis.db`, keys, uploads and `/app/data/workspaces`). The separate `./workspaces` mount at `/app/workspaces` stores projects configured there. Back up both mounts. Use container paths and grant UID 10001 write access before startup. Set `LOOMIS_DOCKER_DATABASE_URL` to override SQLite.

Create a CLI preset or project agent with the Worker field empty to run it on the server. Examples for the project command:

- Codex: `codex exec --json --sandbox workspace-write -`
- Claude Code: `claude -p --permission-mode acceptEdits`
- OpenCode: `opencode run --model openai/gpt-5`

Set provider keys and URLs in `.env` or the Model Hub preset. OpenCode uses its provider configuration or the provider's environment variables. For OpenCode preset overrides, use a model in `provider/model` format and select the same model in the command. If you use CLI login files, add the relevant bind mounts in a Compose override under `/home/loomis/.codex`, `/home/loomis/.claude` (and `.claude.json` if used), or `/home/loomis/.config/opencode` and `/home/loomis/.local/share/opencode`.

## Authentication and security

- On Windows, new game workspaces default to `%LOCALAPPDATA%\Loomis-Beta\game-dev\accounts\account-<id>\workspaces`, not Temp. A folder selected during creation overrides the default.
- Creating a new game workspace requires Loomis to find the selected editor. This checks for a local executable, not whether the generated game will run. GameDev writes game source for Unity, Unreal, Godot and Roblox Studio from your brief without a preset genre. Inspect the model output before opening it. Generation does not run the code. Select the game format next to the name. Loomis shares it with the planning and development models. Open Assets/Scenes/Loomis.unity in Unity or build the C++ module in LoomisGame.uproject in Unreal, then press Play. Large snapshots use a bounded source window. Review and opt into sharing individual edited source files before the next build. See [compiler checks and limitations](docs/native-games.md) for Godot and experimental Windows checks.
- Game notes and attachments stay on this computer. Select **To brief** on a note or an attached UTF-8 TXT or MD file (up to 64 KiB), keep just the excerpt you want, then confirm. This adds a copy to the visible brief. Models receive it when you submit the brief. Loomis leaves the original unchanged and does not import files into the engine automatically.
- Sign in with your username or verified email and password. New email registrations and email linking require a six-digit, single-use code valid for 10 minutes. Configure Brevo or Gmail SMTP in `.env` for email delivery.
- Sign in or register through GitHub Device Flow or the Telegram bot. When creating an account through either provider, choose a Loomis username and password to complete registration. The password policy uses NIST and OWASP guidance on length and common-password screening. Loomis enforces 10–64 characters and applies additional checks for patterns and personal information.
- Reset your password in Desktop or the Telegram bot using a verified email address, linked Telegram account or linked GitHub account. Disconnect email or Telegram by confirming through that channel. Confirm GitHub disconnection with your current password or GitHub Device Flow, depending on your account.
- The Desktop sign-in screen has an interactive CRT background that responds to the pointer and follows the selected theme. The local API binds to loopback by default.

## API

Send `Authorization: Bearer <access_token>` to protected HTTP routes. Desktop authenticates project WebSockets with the `loomis` subprotocol followed by the access token. The full HTTP schema and interactive reference are available in Swagger UI. [Local API docs](http://127.0.0.1:8000/docs)

| Method | Route | Purpose |
| --- | --- | --- |
| GET | `/health` | Check service health |
| POST | `/api/auth/register`, `/api/auth/register/verify` | Start registration and confirm the six-digit email code |
| POST | `/api/auth/login` | Sign in with a username or verified email and password |
| GET / PATCH | `/api/auth/me` | Read the profile or update preferences |
| PATCH | `/api/auth/credentials` | Change the account username or password |
| POST | `/api/auth/github/login/start`, `/api/auth/github/login/poll` | Start or poll GitHub sign-in |
| POST | `/api/auth/telegram/login/start`, `/api/auth/telegram/login/poll` | Start or poll Telegram sign-in |
| POST | `/api/auth/complete-oauth` | Complete provider registration with a Loomis username and password |
| POST | `/api/auth/email/start`, `/api/auth/email/verify` | Link an email address with a six-digit code |
| POST | `/api/auth/generate-link-code` | Generate a one-time code to link Telegram |
| POST | `/api/auth/github/device/start`, `/api/auth/github/device/poll` | Link GitHub through Device Flow |
| POST | `/api/auth/email/unlink/start`, `/api/auth/email/unlink/verify` | Confirm email unlinking by code |
| POST | `/api/auth/telegram/unlink`, `/api/auth/telegram/unlink/poll` | Request or poll confirmation in Telegram |
| DELETE | `/api/auth/github` | Disconnect GitHub with the current password |
| POST | `/api/auth/github/unlink/start`, `/api/auth/github/unlink/poll` | Request or poll GitHub unlink confirmation |
| POST | `/api/auth/recovery/start`, `/api/auth/recovery/account/start` | Start recovery from sign-in or account settings |
| POST | `/api/auth/recovery/verify`, `/api/auth/recovery/poll`, `/api/auth/recovery/github/poll` | Confirm recovery via email, Telegram or GitHub |
| POST | `/api/auth/recovery/finish`, `/api/auth/recovery/account/finish` | Set a new password after confirmation |
| GET / POST | `/api/projects` | List or create projects |
| GET | `/api/projects/dashboard-usage` | Read dashboard token usage |
| GET / PATCH / DELETE | `/api/projects/{project_id}` | Read, update, or delete a project |
| GET / POST | `/api/projects/{project_id}/spec-items` | List or add specification entries |
| POST | `/api/projects/{project_id}/open-folder` | Open the project folder on the machine running the API |
| POST | `/api/projects/{project_id}/actions` | Run project lifecycle actions |
| POST | `/api/projects/{project_id}/chat`, `/api/projects/{project_id}/council/feedback` | Message agents or submit plan feedback |
| POST | `/api/projects/{project_id}/agents/{agent_id}/question` | Ask an agent a question |
| GET / POST | `/api/projects/{project_id}/agents` | List or add agents |
| GET / PATCH / DELETE | `/api/projects/{project_id}/agents/{agent_id}` | Read, update, or remove an agent |
| POST | `/api/projects/{project_id}/agents/test`, `/api/projects/{project_id}/agents/from-hub`, `/api/projects/{project_id}/agents/{agent_id}/retry` | Test a configuration, import a preset, or resume an agent |
| POST | `/api/projects/{project_id}/approvals/{key}`, `/api/projects/{project_id}/clear-view` | Resolve an approval or clear a chat view |
| POST / GET | `/api/projects/{project_id}/media`, `/api/projects/{project_id}/media/{media_id}` | Upload or retrieve project media |
| GET | `/api/projects/{project_id}/history`, `/api/projects/{project_id}/stats`, `/api/projects/{project_id}/commits` | Read history, statistics, or Git commits |
| POST | `/api/projects/{project_id}/push`, `/api/projects/{project_id}/commits/{commit_hash}/rollback` | Push commits or roll back to a commit |
| GET / POST | `/api/hub/models` | List or create model presets |
| PATCH / DELETE | `/api/hub/models/{preset_id}` | Update or delete a model preset |
| GET | `/api/hub/leaderboard` | Read model reliability and latency |
| WS | `/ws/{project_id}` | Stream project status and events |
| WS | `/ws/workers` | Connect a remote worker using the shared worker secret |

## License

Loomis is available under the [PolyForm Noncommercial License 1.0.0](LICENSE). Copyright © 2026 3xstar.

You may run and use Loomis free of charge for personal and noncommercial purposes within the terms of the license. Commercial use, resale, and integration into paid products require separate written permission from the copyright holder.
