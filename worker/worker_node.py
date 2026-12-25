"""Run with python -m worker.worker_node ws://master:8000/ws/workers NODE config.json.

The optional top-level tool_paths map contains executable or installation paths on this node.
"""
import argparse
import asyncio
import json
import logging
import os
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from openai import APIConnectionError, APIStatusError
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from base64 import b64decode, b64encode

from worker.adapters import CLI_PROVIDERS, build_agent
from worker.adapters.api_adapter import ApiAgent, api_model_key
from worker.adapters.base import AgentResult
from worker.adapters.provider_errors import ProviderHTTPError, ProviderOutcomeUnknown, is_transient_error
from worker.processes import ToolBlocked
from worker.deadlines import active_timeout, human_wait
from worker.diagnostics import configure_diagnostics, redact_diagnostic
from worker.git_bridge import GitBridge, GitTransportError


logger = logging.getLogger("loomis.diagnostics.worker")


async def save_worker_changes(bridge, baseline, paths, transport_ref=None):
    async def publish():
        if await bridge.commit(results=await bridge.step_results(baseline, paths, {})):
            if transport_ref:
                await bridge.git("push", "origin", f"HEAD:{transport_ref}")
            else:
                await bridge.push()

    pending = asyncio.create_task(publish())
    try:
        await asyncio.shield(pending)
    except asyncio.CancelledError:
        await pending
        raise


def decode_images(request):
    seen = {}
    for mime, data in request.get("images", []):
        if isinstance(data, dict) and request.get("compact_v2") is True:
            yield mime, seen[data["sha256"]]
        else:
            raw = b64decode(data)
            if request.get("compact_v2") is True:
                seen[sha256(raw).hexdigest()] = raw
            yield mime, raw


async def serve(url, name, config):
    async with connect(url, additional_headers={
        "Authorization": f"Bearer {os.environ['LOOMIS_WORKER_TOKEN']}"
    }, max_size=32 * 1024 * 1024) as socket:
        agents = config["agents"]

        async def local_tool_paths():
            return config.get("tool_paths", {})

        api_models = {
            alias: [api_model_key(agent["model"], agent["settings"], agent["provider"]), agent["settings"].get("temperature", 0.2)]
            for alias, agent in agents.items() if agent["provider"].lower() not in CLI_PROVIDERS
        }
        await socket.send(json.dumps({"node": name, "agents": list(agents), "api_models": api_models,
                                      "worktree_patch": True, "compact_v2": True,
                                      "last_result": config.get("_last_result")}))
        active = None
        active_id = None
        pending_approval = None

        async def reply(key, result):
            # Retain only the last terminal response until the next job. The connection
            # can disappear between workspace cleanup and delivery of this packet.
            packet = {"id": key, **asdict(result)}
            config["_last_result"] = packet
            await socket.send(json.dumps(packet))

        async def stop_active():
            # A timeout can already be draining writes. A second cancel must not
            # interrupt the final patch export or delivery of a terminal packet.
            if not active.cancelling() and config.get("_last_result", {}).get("id") != active_id:
                active.cancel()
            await asyncio.gather(active, return_exceptions=True)

        async def execute(request):
            nonlocal pending_approval
            agent = None
            workspace_patch = None

            async def approve(command):
                nonlocal pending_approval
                pending_approval = asyncio.get_running_loop().create_future()
                try:
                    await socket.send(json.dumps({"type": "approval", "id": request["id"], "command": command}))
                    with human_wait():
                        return await pending_approval
                finally:
                    pending_approval = None

            async def execute_task(workspace):
                prompt = request["prompt"]
                prefix = request.get("context", "")
                compact = request.get("compact_v2") is True
                if isinstance(agent, ApiAgent):
                    if not compact and prefix and prompt.startswith(f"{prefix}\n\n"):
                        prompt = prompt[len(prefix) + 2:]
                    return await agent.execute_task(
                        prompt, workspace, request["timeout"], prefix=prefix,
                        **(request.get("api_step") or {}),
                    )
                if compact and prefix:
                    prompt = f"{prefix}\n\n{prompt}"
                return await agent.execute_task(prompt, workspace, request["timeout"])

            try:
                operation = request["operation"]
                definition = agents[request["agent"]]
                # CLI adapters use this callback for their own restricted operations.
                # API jobs need a listener only for step-by-step execution.
                cli = definition["provider"].lower() in CLI_PROVIDERS
                consent = operation == "execute" and request.get("api_command_approval") is True
                agent = build_agent(
                    **definition, approval=approve if (cli and operation != "test") or consent else None,
                    instruction=request.get("instruction", ""), max_tokens=request.get("max_tokens"),
                    tool_path_source=local_tool_paths,
                    images=list(decode_images(request)),
                )
                if isinstance(agent, ApiAgent) and operation not in {"test", "plan"}:
                    agent.propagate_network_errors = True
                async with active_timeout(request["timeout"]):
                    if operation == "execute" and request.get("workspace_patch") is not None:
                        project_id = request["project_id"]
                        checkout = Path(config["workspaces"][str(project_id)]).resolve(strict=True)
                        with TemporaryDirectory(prefix="loomis-work-", dir=checkout.parent) as directory:
                            workspace = Path(directory)
                            bridge = GitBridge(workspace, project_id)
                            await bridge.git("init")
                            if request.get("workspace_base") is not None:
                                await bridge.populate_base(GitBridge(checkout, project_id), request["workspace_base"])
                            await bridge.apply_worktree_patch(b64decode(request["workspace_patch"], validate=True))
                            baseline = await bridge.work_tree()
                            try:
                                result = await execute_task(workspace)
                            finally:
                                patch = await bridge.export_worktree_patch(baseline)
                                workspace_patch = b64encode(patch).decode("ascii")
                    elif operation == "execute":
                        project_id = request["project_id"]
                        workspace = Path(config["workspaces"][str(project_id)]).resolve(strict=True)
                        bridge = GitBridge(workspace, project_id)
                        await bridge.initialize()
                        if await bridge.git("status", "--porcelain"):
                            raise RuntimeError("Worker checkout must be clean")
                        transport_ref = request.get("transport_ref")
                        if transport_ref:
                            head = await bridge.head()
                            branch = await bridge.git("symbolic-ref", "--short", "-q", "HEAD", allowed=(0, 1))
                            await bridge.fetch_transport(transport_ref)
                            await bridge.git("switch", "--detach", "FETCH_HEAD")
                        else:
                            await bridge.prepare()
                            await bridge.pull()
                        baseline = await bridge.work_tree()
                        target = (request.get("api_step") or {}).get("target_path")
                        paths = {target} if target else set()
                        try:
                            result = await execute_task(workspace)
                            paths.update((result.tool_state or {}).get("written_files", []))
                        finally:
                            try:
                                await save_worker_changes(bridge, baseline, paths, transport_ref)
                            finally:
                                if transport_ref and head:
                                    if branch:
                                        await bridge.git("switch", branch)
                                    else:
                                        await bridge.git("switch", "--detach", head)
                    elif operation == "meeting":
                        result = await agent.participate_in_meeting(request["context"])
                    elif operation == "plan" and isinstance(agent, ApiAgent):
                        result = await agent.draft_plan(request["prompt"], request["context"], request["timeout"])
                    elif operation == "decompose" and isinstance(agent, ApiAgent):
                        prompt, context = request["prompt"], request["context"]
                        result = await agent.complete_chat(
                            [{"role": "user", "content": f"{prompt}\n\n{context}"}], request["timeout"],
                        )
                    elif operation in {"question", "test", "plan", "decompose"}:
                        result = await agent.ask_question(request["prompt"], request["context"])
                    else:
                        raise ValueError("Unknown worker operation")
            except ToolBlocked as exc:
                result = AgentResult("tool_blocked", str(exc), getattr(agent, "tokens_used", 0))
            except ProviderOutcomeUnknown as exc:
                result = AgentResult("outcome_unknown", str(exc), getattr(agent, "tokens_used", 0))
            except APIStatusError as exc:
                error = ProviderHTTPError(exc)
                result = AgentResult("transient_error" if error.transient else "error", str(error))
            except (httpx.RequestError, APIConnectionError, GitTransportError) as exc:
                result = AgentResult("network_error", str(exc), getattr(agent, "tokens_used", 0))
            except TimeoutError:
                result = AgentResult("timeout", f"Истёк дедлайн воркера ({request['timeout']:g} с).",
                                     getattr(agent, "tokens_used", 0))
            except asyncio.CancelledError:
                logger.warning("Worker %s project=%s job=%s interrupted", name, request["project_id"], request["id"])
                await reply(request["id"], AgentResult(
                    "timeout", "Выполнение запроса на воркере прервано.", getattr(agent, "tokens_used", 0),
                    workspace_patch=workspace_patch,
                ))
                raise
            except (KeyError, ValueError, OSError, RuntimeError) as exc:
                result = AgentResult("transient_error" if is_transient_error(exc) else "error",
                                     str(exc), getattr(agent, "tokens_used", 0))
            if result.status != "success" or not result.message.strip():
                options = agents.get(request["agent"], {}).get("settings", {})
                secrets = [options.get("api_key"), options.get("apiKey"), os.getenv(options.get("api_key_env") or "")]
                logger.warning("Worker %s project=%s job=%s operation=%s status=%s budget=%ss reason=%s",
                               name, request["project_id"], request["id"], request["operation"], result.status,
                               request["timeout"], redact_diagnostic(result.message or "Пустой ответ", secrets)[:4000])
            if isinstance(agent, ApiAgent):
                result.cacheable = agent.used_requested_temperature
            result.workspace_patch = workspace_patch
            await reply(request["id"], result)

        try:
            async for packet in socket:
                request = json.loads(packet)
                if request.get("type") == "workspace_base":
                    project_id = request["project_id"]
                    try:
                        checkout = Path(config["workspaces"][str(project_id)]).resolve(strict=True)
                        tree = await GitBridge(checkout, project_id).head_tree()
                    except (KeyError, ValueError, OSError, RuntimeError):
                        tree = None
                    await socket.send(json.dumps({"type": "workspace_base", "id": request["id"], "tree": tree}))
                elif request.get("type") == "approval_result":
                    if request["id"] == active_id and pending_approval and not pending_approval.done():
                        pending_approval.set_result(request["approved"] is True)
                elif request.get("type") == "cancel":
                    if request["id"] == active_id and active and not active.done():
                        await stop_active()
                        active = None
                elif active is None or active.done():
                    if active is not None:
                        await active
                    config.pop("_last_result", None)
                    active_id = request["id"]
                    active = asyncio.create_task(execute(request))
                    # Enter execute's cancellation handler before reading a queued cancel.
                    await asyncio.sleep(0)
                del request, packet
        finally:
            if active is not None:
                await stop_active()


async def reconnect(url, name, config):
    while True:
        try:
            await serve(url, name, config)
        except (ConnectionClosed, OSError) as exc:
            logger.warning("Worker %s disconnected (%s, code=%s)", name, type(exc).__name__,
                           getattr(exc, "code", None))
        await asyncio.sleep(3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("node")
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    configure_diagnostics()
    logger.info("Worker %s starting", args.node)
    asyncio.run(reconnect(args.url, args.node, json.loads(args.config.read_text(encoding="utf-8"))))
