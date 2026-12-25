import asyncio
import logging
from base64 import b64encode
from contextvars import copy_context
from hashlib import sha256

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select

from backend.api.auth import user_for_token
from backend.database.db import async_session_factory
from backend.database.models import Project
from worker.deadlines import active_timeout

router = APIRouter()
logger = logging.getLogger("loomis.diagnostics.ws")
MAX_WORKER_IMAGE_BYTES = 20 * 1024 * 1024


class ConnectionManager:
    def __init__(self):
        self.connections: dict[int, set[WebSocket]] = {}

    async def connect(self, project_id: int, socket: WebSocket, subprotocol: str | None = None) -> None:
        await socket.accept(subprotocol=subprotocol)
        self.connections.setdefault(project_id, set()).add(socket)

    def disconnect(self, project_id: int, socket: WebSocket) -> None:
        sockets = self.connections.get(project_id)
        if sockets is not None:
            sockets.discard(socket)
            if not sockets:
                self.connections.pop(project_id)

    async def broadcast(self, project_id: int, event: dict) -> None:
        async def send(socket: WebSocket) -> None:
            try:
                await asyncio.wait_for(socket.send_json(event), timeout=5)
            except (OSError, RuntimeError, TimeoutError, WebSocketDisconnect):
                self.disconnect(project_id, socket)
                try:
                    await asyncio.wait_for(socket.close(code=1011), timeout=5)
                except (OSError, RuntimeError, TimeoutError, WebSocketDisconnect):
                    pass

        await asyncio.gather(*(send(socket) for socket in tuple(self.connections.get(project_id, ()))))

    async def publish_status(self, project_id: int, status: str) -> None:
        logger.info("Project %s status=%s", project_id, status)
        await self.broadcast(project_id, {"type": "status", "project_id": project_id, "status": status})

    async def publish_log(self, project_id: int, message: str) -> None:
        await self.broadcast(project_id, {"type": "log", "project_id": project_id, "message": message})

    async def close_project(self, project_id: int) -> None:
        await self.publish_status(project_id, "deleted")
        sockets = self.connections.pop(project_id, ())
        await asyncio.gather(*(socket.close() for socket in sockets), return_exceptions=True)


manager = ConnectionManager()


@router.websocket("/ws/{project_id:int}")
async def project_events(socket: WebSocket, project_id: int):
    scheme, _, token = socket.headers.get("authorization", "").partition(" ")
    protocols = socket.scope.get("subprotocols", [])
    subprotocol = None
    if not scheme and len(protocols) == 2 and protocols[0] == "loomis":
        scheme, token = "bearer", protocols[1]
        subprotocol = "loomis"
    async with async_session_factory() as session:
        user = await user_for_token(session, token if scheme.lower() == "bearer" else None)
        project = None if user is None else await session.scalar(
            select(Project).where(Project.id == project_id, Project.owner_id == user.id, Project.deleted_at.is_(None))
        )
    if project is None:
        await socket.close(code=1008)
        return

    await manager.connect(project_id, socket, subprotocol=subprotocol)
    try:
        await socket.send_json({
            "type": "status", "project_id": project_id, "status": project.status, "snapshot": True,
        })
        while (await socket.receive())["type"] != "websocket.disconnect":
            pass
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(project_id, socket)



def encode_images(images, compact):
    seen = set()
    for mime, data in images:
        if compact:
            digest = sha256(data).hexdigest()
            if digest in seen:
                yield mime, {"sha256": digest}
                continue
            seen.add(digest)
        yield mime, b64encode(data).decode("ascii")


class WorkerPool:
    def __init__(self):
        self.nodes = {}
        self.pending = {}

    def accept_result(self, node, packet):
        from worker.adapters.base import AgentResult, TokenUsage

        future = self.pending.get((node, packet.get("id")))
        if future is None or future.done():
            return
        status = packet["status"]
        if status not in {"success", "rate_limit", "timeout", "network_error", "error",
                          "unsupported_media", "tool_blocked", "empty_step", "transient_error", "interrupted",
                          "outcome_unknown", "channel_unavailable"}:
            raise ValueError("Unknown worker status")
        tokens = int(packet["tokens"])
        usage = TokenUsage.parse(packet["usage"]) if isinstance(packet.get("usage"), dict) else None
        if usage is None or usage.total != tokens:
            usage = TokenUsage(total=tokens, usage_unknown=not tokens)
        future.set_result(AgentResult(status, str(packet["message"]), tokens,
                                      packet.get("terminal"), packet.get("cacheable") is True,
                                      packet.get("tool_state"), packet.get("workspace_patch"), usage))

    async def waiting(self, project_id):
        await manager.publish_log(project_id, "Ожидается подтверждение остановки от воркера.")

    async def confirmed_base(self, peer, key, project_id, bridge, timeout):
        tree = await bridge.head_tree()
        if not tree:
            return None
        # No execution has started yet. Cancellation here needs no terminal packet.
        response = asyncio.get_running_loop().create_future()
        peer["probe"] = (key, response)
        try:
            async with active_timeout(timeout):
                await peer["socket"].send_json({"type": "workspace_base", "id": key, "project_id": project_id})
                return tree if await response == tree else None
        finally:
            peer.pop("probe", None)

    async def dispatch(self, node, agent, project_id, operation, prompt, context, timeout, *,
                       instruction="", images=(), on_interrupted=None, transport_ref=None, max_tokens=None,
                       api_step=None, workspace_patch=None, workspace_bridge=None, api_command_approval=False):
        from uuid import uuid4

        from worker.adapters.base import AgentResult

        image_size = sum(len(data) for _, data in images)
        if image_size > MAX_WORKER_IMAGE_BYTES:
            return AgentResult("error", "Общий размер вложений для воркера превышает 20 МБ.")
        peer = self.nodes.get(node)
        if peer is None or agent not in peer["agents"]:
            return AgentResult("error", "Воркер или агент недоступен.")
        if (workspace_patch is not None or workspace_bridge is not None) and not peer.get("worktree_patch"):
            return AgentResult("error", "Обновите удалённый воркер для выполнения задач без коммита.")
        async with peer["lock"]:
            if self.nodes.get(node) is not peer:
                return AgentResult("error", "Воркер отключился.")
            key = uuid4().hex
            compact = peer.get("compact_v2") is True
            if operation == "execute" and context and not compact:
                prompt = f"{context}\n\n{prompt}"
            base = None
            if workspace_bridge is not None:
                if compact:
                    base = await self.confirmed_base(peer, key, project_id, workspace_bridge, timeout)
                workspace_patch = await workspace_bridge.export_worktree_patch(base)
                if self.nodes.get(node) is not peer:
                    return AgentResult("error", "Воркер отключился.")
            if workspace_patch is not None and len(workspace_patch) + image_size > MAX_WORKER_IMAGE_BYTES:
                return AgentResult("error", "Общий размер файлов и вложений для воркера превышает 20 МБ.")
            future = asyncio.get_running_loop().create_future()
            self.pending[node, key] = future
            try:
                async with active_timeout(timeout):
                    peer["job"] = (key, project_id, future, copy_context())
                    try:
                        await peer["socket"].send_json({
                            "id": key, "project_id": project_id, "agent": agent,
                            "operation": operation, "prompt": prompt, "context": context, "timeout": timeout,
                            "instruction": instruction, "transport_ref": transport_ref, "max_tokens": max_tokens,
                            "api_step": api_step,
                            **({"api_command_approval": True} if api_command_approval else {}),
                            "workspace_patch": b64encode(workspace_patch).decode("ascii") if workspace_patch is not None else None,
                            "images": list(encode_images(images, compact)),
                            **({"compact_v2": True, "workspace_base": base} if compact else {}),
                        })
                    except (OSError, RuntimeError, WebSocketDisconnect):
                        await self.waiting(project_id)
                    return await asyncio.shield(future)
            except (asyncio.CancelledError, TimeoutError):
                async def cancel_and_wait():
                    try:
                        await asyncio.wait_for(peer["socket"].send_json({"type": "cancel", "id": key}), 3)
                    except (OSError, RuntimeError, WebSocketDisconnect, TimeoutError):
                        pass
                    if not future.done():
                        await self.waiting(project_id)
                    return await future

                # A second timeout or user pause must not release the writer during cleanup.
                cleanup = asyncio.create_task(cancel_and_wait())
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        continue
                interrupted = cleanup.result()
                if on_interrupted is not None:
                    on_interrupted(interrupted)
                raise
            finally:
                self.pending.pop((node, key), None)
                peer["job"] = None
                if peer["approval"]:
                    peer["approval"].cancel()
                    await asyncio.gather(peer["approval"], return_exceptions=True)
                    peer["approval"] = None


workers = WorkerPool()


@router.websocket("/ws/workers")
async def worker_events(socket: WebSocket):
    import secrets

    from backend.settings import settings

    expected = settings.loomis_worker_token
    supplied = socket.headers.get("authorization", "").encode()
    if not expected or not secrets.compare_digest(supplied, f"Bearer {expected}".encode()):
        await socket.close(code=1008)
        return
    await socket.accept()
    node, peer = None, None
    disconnect_reason = "Воркер закрыл соединение."
    try:
        registration = await asyncio.wait_for(socket.receive_json(), 10)
        node = registration["node"]
        agents = registration["agents"]
        if (not isinstance(node, str) or not node or node in workers.nodes
                or not isinstance(agents, list) or not all(isinstance(name, str) for name in agents)):
            await socket.close(code=1008)
            return
        api_models = registration.get("api_models", {})
        if not isinstance(api_models, dict):
            await socket.close(code=1008)
            return
        peer = {"socket": socket, "agents": set(agents), "api_models": api_models,
                "worktree_patch": registration.get("worktree_patch") is True,
                "compact_v2": registration.get("compact_v2") is True,
                "lock": asyncio.Lock(), "job": None, "approval": None}
        if registration.get("last_result"):
            workers.accept_result(node, registration["last_result"])
        workers.nodes[node] = peer

        async def approve(command, job):
            from backend.core.orchestrator import orchestrator

            approved = await orchestrator.request_approval(job[1], command)
            if peer["job"] is job:
                await socket.send_json({"type": "approval_result", "id": job[0], "approved": approved})

        while True:
            packet = await socket.receive_json()
            if packet.get("type") == "workspace_base":
                probe = peer.get("probe")
                if probe and packet.get("id") == probe[0] and not probe[1].done():
                    probe[1].set_result(packet.get("tree"))
                continue
            job = peer["job"]
            if job is None or packet.get("id") != job[0] or job[2].done():
                continue
            if packet.get("type") == "approval":
                if peer["approval"] is None or peer["approval"].done():
                    peer["approval"] = asyncio.create_task(
                        approve(str(packet["command"])[:4000], job), context=job[3].copy(),
                    )
                continue
            workers.accept_result(node, packet)
    except WebSocketDisconnect as exc:
        disconnect_reason = f"Воркер отключился (WebSocket {exc.code})."
    except TimeoutError:
        disconnect_reason = "Истёк срок регистрации воркера."
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        disconnect_reason = f"Некорректный ответ воркера ({type(exc).__name__})."
    finally:
        if peer is not None:
            workers.nodes.pop(node, None)
            probe = peer.get("probe")
            if probe and not probe[1].done():
                probe[1].set_exception(RuntimeError(disconnect_reason))
            job = peer["job"]
            logger.warning("Worker %s project=%s: %s", node, job[1] if job else None, disconnect_reason)
            if job is not None and not job[2].done():
                if peer["approval"]:
                    peer["approval"].cancel()
                await workers.waiting(job[1])
        try:
            await socket.close()
        except (OSError, RuntimeError, WebSocketDisconnect):
            pass
