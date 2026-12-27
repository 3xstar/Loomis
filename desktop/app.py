import multiprocessing
import os
import re
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    stderr_path = os.environ.get("LOOMIS_DESKTOP_STDERR") or os.devnull
    sys.stderr = open(stderr_path, "a", encoding="utf-8", buffering=1)

import json
from base64 import b64decode, b64encode
import socket
import subprocess
import webbrowser
from http.client import HTTPConnection, HTTPException
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock, Thread
from time import monotonic, sleep, time
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, build_opener

FROZEN = getattr(sys, "frozen", False)
if not FROZEN and __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.core.local_ports import read_desktop_port
from backend.release import PROFILE_FOLDER, WINDOW_TITLE
from backend.settings import ASSET_ROOT, PROFILE_ROOT, ROOT, USER_DATA_ROOT
from desktop.folders import open_in_explorer
from desktop import components
from worker.gamedev.source_project import MAX_PROJECT
from desktop.game_dev import DesktopGameDev, GameDevBridgeError, bridge_reply

GAME_DEV_ROOT = (USER_DATA_ROOT if sys.platform == "win32" else PROFILE_ROOT) / "game-dev"
SESSION_PATH = PROFILE_ROOT / "desktop_session.json"
PREFERENCES_PATH = SESSION_PATH.with_name("desktop_preferences.json")

ICON_PATH = ASSET_ROOT / "desktop" / "ui" / "logo.ico"


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def prepare_windows_icon() -> None:
    from PIL import Image

    with Image.open(ICON_PATH.with_name("favicon.png")) as source:
        icon = source.convert("RGBA").resize((256, 256), Image.Resampling.LANCZOS)
    with BytesIO() as output:
        icon.save(output, format="ICO", sizes=[(size, size) for size in (16, 32, 48, 64, 128, 256)])
        data = output.getvalue()
    if not ICON_PATH.exists() or ICON_PATH.read_bytes() != data:
        write_atomic(ICON_PATH, data)


def is_game_dev_page(url, desktop_origin) -> bool:
    try:
        page = urlsplit(url)
        return bool(
            desktop_origin and f"{page.scheme}://{page.netloc}" == desktop_origin
            and page.path == "/"
            and parse_qs(page.query, max_num_fields=16).get("desktop") == ["1"]
        )
    except (AttributeError, TypeError, ValueError):
        return False


def game_dev_message_allowed(message, source, desktop_origin) -> bool:
    # Preserve the rest of the app's bridge as-is. On WebView2, inspect the
    # actual sender for protected local actions, not just the top-level URL.
    try:
        payload = json.loads(message)
    except (TypeError, ValueError, RecursionError):
        return True
    if isinstance(payload, dict):
        # GameDev accepts only the native array envelope, even if an older
        # webview parser is permissive about other JSON shapes.
        return not any(name.startswith("game_dev_") or name in {"project_open_local_folder", "install_components"} for name in payload)
    protected = (
        isinstance(payload, list) and payload and isinstance(payload[0], str)
        and (payload[0].startswith("game_dev_") or payload[0] in {"project_open_local_folder", "install_components"})
    )
    if not protected:
        return True
    if len(payload) != 3:
        return False
    try:
        sender_url = source() if callable(source) else source
    except Exception:
        return False
    return is_game_dev_page(sender_url, desktop_origin)


class DesktopAPI:
    def __init__(self, desktop_origin: str | None = None) -> None:
        self._preferences_lock = Lock()
        self._close_confirmed = False
        self._desktop_origin = desktop_origin
        self._game_dev_lock = Lock()
        self._game_dev_accounts: dict[int, DesktopGameDev] = {}

    def _guard_close(self, url) -> bool:
        if self._close_confirmed:
            return True
        with self._game_dev_lock:
            game_dev_busy = any(workspace.busy for workspace in self._game_dev_accounts.values())
        if not game_dev_busy:
            try:
                with build_opener(ProxyHandler({})).open(f"{url}/health", timeout=1) as response:
                    if not json.load(response).get("active_work"):
                        if not is_game_dev_page(self._window.get_current_url(), self._desktop_origin):
                            return True
                        Thread(target=self._window.run_js, args=(
                            "window.closeLoomisAfterDrafts ? window.closeLoomisAfterDrafts() : window.pywebview?.api.close_window()",
                        ), daemon=True).start()
                        return False
            except (OSError, URLError, ValueError):
                pass
        Thread(target=self._window.run_js, args=("window.showLoomisCloseGuard?.()",), daemon=True).start()
        return False

    def open_external_link(self, url: str) -> bool:
        try:
            target = urlsplit(url)
            if target.scheme not in {"http", "https"} or not target.hostname:
                return False
        except (TypeError, ValueError, AttributeError):
            return False
        return webbrowser.open(url, new=2)

    def close_window(self) -> None:
        self._close_confirmed = True
        self._window.destroy()

    def save_session(self, token: str, refresh_token: str | None = None) -> None:
        data = json.dumps({"access_token": token, "refresh_token": refresh_token}).encode("utf-8")
        if sys.platform == "win32":
            from win32crypt import CryptProtectData

            protected = CryptProtectData(data, None, None, None, None, 1)
            data = json.dumps({"protected": b64encode(protected).decode("ascii")}).encode("utf-8")
        write_atomic(SESSION_PATH, data)

    def load_preferences(self) -> dict:
        try:
            data = json.loads(PREFERENCES_PATH.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save_preferences(self, changes: dict) -> None:
        with self._preferences_lock:
            preferences = self.load_preferences()
            preferences.update(changes)
            write_atomic(PREFERENCES_PATH, json.dumps(preferences, ensure_ascii=False).encode("utf-8"))

    def load_session(self) -> dict | None:
        try:
            data = json.loads(SESSION_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "protected" in data and sys.platform == "win32":
                from pywintypes import error as WindowsError
                from win32crypt import CryptUnprotectData

                try:
                    _, unprotected = CryptUnprotectData(b64decode(data["protected"], validate=True), None, None, None, 1)
                except (TypeError, ValueError, WindowsError):
                    return None
                data = json.loads(unprotected)
        except (FileNotFoundError, ValueError):
            return None
        if isinstance(data, dict) and isinstance(data.get("access_token"), str) and data["access_token"]:
            return data
        return None

    def clear_session(self) -> None:
        SESSION_PATH.unlink(missing_ok=True)

    def get_clipboard_files(self) -> list[dict[str, str]]:
        if sys.platform != "win32":
            return []

        from ctypes import WinDLL, create_unicode_buffer
        from ctypes.wintypes import BOOL, HANDLE, HWND, LPWSTR, UINT

        user32 = WinDLL("user32")
        user32.OpenClipboard.argtypes = (HWND,)
        user32.OpenClipboard.restype = BOOL
        user32.CloseClipboard.argtypes = ()
        user32.CloseClipboard.restype = BOOL
        user32.GetClipboardData.argtypes = (UINT,)
        user32.GetClipboardData.restype = HANDLE
        query_file = WinDLL("shell32").DragQueryFileW
        query_file.argtypes = (HANDLE, UINT, LPWSTR, UINT)
        query_file.restype = UINT

        for _ in range(5):
            if user32.OpenClipboard(None):
                break
            sleep(0.01)
        else:
            return []

        paths = []
        try:
            drop = user32.GetClipboardData(15)  # CF_HDROP
            if not drop:
                return []
            for index in range(query_file(drop, 0xFFFFFFFF, None, 0)):
                length = query_file(drop, index, None, 0)
                if length:
                    buffer = create_unicode_buffer(length + 1)
                    if query_file(drop, index, buffer, len(buffer)):
                        paths.append(Path(buffer.value))
        finally:
            user32.CloseClipboard()

        if not paths:
            return []

        from backend.core.media import MAX_MEDIA_BYTES

        files = []
        for path in paths:
            try:
                with path.open("rb") as stream:
                    data = stream.read(MAX_MEDIA_BYTES + 1)
            except OSError:
                if not path.is_dir():
                    files.append({"name": path.name, "error": "Не удалось прочитать файл."})
                continue
            if not data or len(data) > MAX_MEDIA_BYTES:
                files.append({"name": path.name, "error": "Размер файла должен быть от 1 байта до 5 МБ."})
                continue
            files.append({"name": path.name, "data": b64encode(data).decode("ascii")})
        return files

    def _select_path(self, folder: bool) -> str | None:
        import webview

        file_dialog = getattr(webview, "FileDialog", None)
        if folder:
            dialog_type = file_dialog.FOLDER if file_dialog is not None else webview.FOLDER_DIALOG
            paths = self._window.create_file_dialog(dialog_type)
        else:
            dialog_type = file_dialog.OPEN if file_dialog is not None else webview.OPEN_DIALOG
            paths = self._window.create_file_dialog(
                dialog_type, allow_multiple=False, file_types=("Programs (*.exe;*.cmd;*.bat;*.com)",),
            )
        if isinstance(paths, str):
            return paths or None
        return paths[0] if paths else None

    def select_folder(self) -> str | None:
        return self._select_path(folder=True)

    def select_tool_path(self, folder: bool = False) -> str | None:
        return self._select_path(folder)

    def _project_folder_location(self, token: str, project_id: int) -> Path:
        origin = urlsplit(self._desktop_origin)
        if origin.scheme != "http" or origin.hostname != "127.0.0.1" or not origin.port:
            raise GameDevBridgeError("connection", "Не удалось связаться с Loomis на этом ПК.")
        client = HTTPConnection(origin.hostname, origin.port, timeout=4)
        try:
            client.request("GET", f"/api/projects/{project_id}/folder-location",
                           headers={"Authorization": "Bearer " + token})
            with client.getresponse() as response:
                if response.status in {401, 403}:
                    raise GameDevBridgeError("account_required", "Войдите в Loomis, чтобы открыть папку проекта.")
                if response.status in {404, 409}:
                    raise GameDevBridgeError("folder_missing", "Папка проекта не найдена.")
                if response.status != 200:
                    raise GameDevBridgeError("io_error", "Не удалось открыть папку проекта.")
                raw = response.read(16385)
            if len(raw) > 16384:
                raise ValueError("Oversized folder response")
            reply = json.loads(raw)
            path = Path(reply.get("path")) if isinstance(reply, dict) else None
            if path is None or not path.is_absolute() or not path.is_dir():
                raise GameDevBridgeError("folder_missing", "Папка проекта не найдена.")
            return path
        except (HTTPException, OSError, TypeError, ValueError) as error:
            if isinstance(error, GameDevBridgeError):
                raise
            raise GameDevBridgeError("connection", "Не удалось проверить папку проекта.") from None
        finally:
            client.close()

    def install_components(self, names, english=False):
        try:
            session = self.load_session()

            def current():
                return (session and is_game_dev_page(self._window.get_current_url(), self._desktop_origin)
                        and self.load_session() == session and self._workspace_owner(session["access_token"]))

            if current():
                return components.install(names, self._window.create_confirmation_dialog, current, english is True)
        except (AttributeError, KeyError, TypeError, ValueError, RuntimeError, OSError, GameDevBridgeError):
            pass
        return {"ok": False, "code": "unavailable"}

    def project_open_local_folder(self, project_id: int, publication=None):
        if sys.platform != "win32":
            return {"ok": False, "code": "not_windows"}
        try:
            current_url = self._window.get_current_url()
        except Exception:
            current_url = None
        if not is_game_dev_page(current_url, self._desktop_origin):
            return {"ok": False, "code": "unavailable", "error": "Откройте проект в приложении Loomis."}
        if type(project_id) is not int or not 1 <= project_id <= 2**31 - 1:
            return {"ok": False, "code": "invalid_input", "error": "Выберите проект."}
        denied = {"ok": False, "code": "account_required", "error": "Войдите в Loomis, чтобы открыть папку проекта."}

        def reveal():
            session = self.load_session()
            if session is None:
                return denied
            path = self._project_folder_location(session["access_token"], project_id)
            if self.load_session() != session:
                return denied
            if publication is not None:
                from worker.step_workspace import PENDING, pending_publication, publication_store
                try:
                    if not isinstance(publication, str) or pending_publication(path) != publication:
                        return {"ok": False, "code": "folder_missing"}
                    path = publication_store(path) / PENDING / publication
                except (OSError, RuntimeError, ValueError):
                    return {"ok": False, "code": "folder_missing"}
            try:
                open_in_explorer(path)
            except OSError:
                raise GameDevBridgeError("io_error", "Не удалось открыть папку проекта.") from None
            return {"ok": True}

        return bridge_reply(reveal)

    def _workspace_owner(self, token: str) -> int | None:
        # Fixed embedded loopback destination; no redirects, proxy or Relay.
        try:
            origin = urlsplit(self._desktop_origin)
            if origin.scheme != "http" or origin.hostname != "127.0.0.1" or not origin.port:
                return None
            client = HTTPConnection(origin.hostname, origin.port, timeout=3)
            try:
                client.request("GET", "/api/desktop/workspace-owner", headers={"Authorization": "Bearer " + token})
                with client.getresponse() as response:
                    if response.status in {401, 403}:
                        return None
                    if response.status != 200:
                        raise GameDevBridgeError("connection", "Could not verify the account with Loomis.")
                    raw = response.read(257)
                if len(raw) > 256:
                    return None
                data = json.loads(raw)
                account_id = data.get("account_id") if isinstance(data, dict) else None
                return account_id if type(account_id) is int and account_id > 0 else None
            finally:
                client.close()
        except (HTTPException, OSError, TypeError, ValueError):
            raise GameDevBridgeError("connection", "Could not verify the account with Loomis.") from None

    def _game_design_request(self, token, method, suffix, data=None):
        origin = urlsplit(self._desktop_origin)
        if origin.scheme != "http" or origin.hostname != "127.0.0.1" or not origin.port:
            raise GameDevBridgeError("connection", "Could not reach Loomis on this computer.")
        body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
        # One 120 s text completion per explicitly requested preset, plus local IPC.
        timeout = 5
        if suffix == "models/check":
            ids = (data or {}).get("preset_ids")
            timeout = 10 + 120 * (min(3, len(ids)) if isinstance(ids, list) and ids else 1)
        client = HTTPConnection(origin.hostname, origin.port, timeout=timeout)
        try:
            path = "/api/desktop/game-designs" + ("/" + suffix if suffix else "")
            client.request(method, path, body=body, headers={
                "Authorization": "Bearer " + token, "Content-Type": "application/json",
            })
            with client.getresponse() as response:
                if response.status == 404 and suffix and suffix != "models" and "/" not in suffix and method == "GET":
                    return None
                if response.status in {401, 403}:
                    raise GameDevBridgeError("account_required", "Sign in to a verified Loomis account.")
                if response.status == 404 and suffix.endswith("/connection"):
                    raise GameDevBridgeError("model_unavailable", "The model preset is no longer available.")
                if response.status == 409 and (not suffix or suffix.startswith("plan/")):
                    raw = response.read(4096)
                    payload = json.loads(raw)
                    detail = payload.get("detail") if isinstance(payload, dict) else None
                    if isinstance(detail, dict) and detail.get("code") == "source_missing":
                        raise GameDevBridgeError("source_missing", "The selected source receipt is missing.")
                    if suffix:
                        raise GameDevBridgeError("plan_conflict", "The current game plan changed.")
                    if isinstance(detail, dict) and detail.get("code") == "plan_required":
                        raise GameDevBridgeError("plan_required", "Approve the current game plan before building.")
                    raise GameDevBridgeError("connection", "Game design status was not confirmed.")
                if response.status == 422:
                    raise GameDevBridgeError("invalid_input", "Check the selected model, brief and source revision.")
                if response.status != 200:
                    raise GameDevBridgeError("connection", "Game design status was not confirmed.")
                # Only project receipts can contain the complete multi-file game.
                limit = MAX_PROJECT + 65536 if not suffix or re.fullmatch(r"[a-f0-9-]{36}", suffix) else 65536
                raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("Oversized game response")
            result = json.loads(raw)
            if not isinstance(result, list if suffix == "models" else dict):
                raise ValueError("Unexpected game response")
            return result
        except GameDevBridgeError:
            raise
        except (HTTPException, OSError, TypeError, ValueError):
            raise GameDevBridgeError("connection", "Could not confirm the request with Loomis.") from None
        finally:
            client.close()

    def _game_dev_call(self, action, *args):
        try:
            current_url = self._window.get_current_url()
        except Exception:
            # The native window may be disposed when a queued bridge call arrives.
            current_url = None
        if not is_game_dev_page(current_url, self._desktop_origin):
            return {"ok": False, "code": "unavailable", "error": "Open the Loomis desktop window to use GameDev."}
        denied = {"ok": False, "code": "account_required", "error": "Sign in to a verified Loomis account."}
        try:
            session = self.load_session()
            if not session:
                return denied

            def request(method, suffix, data=None):
                if self.load_session() != session:
                    raise GameDevBridgeError("account_required", "The Loomis session changed.")
                return self._game_design_request(session["access_token"], method, suffix, data)

            if action == "probe_model":
                preset_id, = args
                if type(preset_id) is not int or not 1 <= preset_id <= 2**31 - 1:
                    return {"ok": False, "code": "invalid_input", "error": "Select your model first."}
                # No account filesystem access. The embedded endpoint checks ownership
                # directly so transport failure isn't mistaken for a sign-in error.
                result = bridge_reply(lambda: {"ok": True, **request("GET", f"models/{preset_id}/connection")})
            elif action == "probe_team":
                options, = args
                if not isinstance(options, dict):
                    return {"ok": False, "code": "invalid_input"}
                result = bridge_reply(lambda: {"ok": True, **request("POST", "models/check", options)})
            elif action == "models":
                result = bridge_reply(lambda: {"ok": True, "models": request("GET", "models")})
            else:
                account_id = self._workspace_owner(session["access_token"])
                if type(account_id) is not int or account_id <= 0 or self.load_session() != session:
                    return denied
                with self._game_dev_lock:
                    workspace = self._game_dev_accounts.get(account_id)
                    if workspace is None:
                        root = GAME_DEV_ROOT / "accounts" / f"account-{account_id}"
                        workspace = DesktopGameDev(root, self._select_game_dev_file)
                        self._game_dev_accounts[account_id] = workspace
                if action in {"generate", "repair_scripts", "resume_design", "dismiss_design", "apply_guidance", "stats", "progress", "plan_get", "plan_start", "plan_approve"}:
                    result = bridge_reply(getattr(workspace, action), request, *args)
                elif action in {"material", "workspace_action", "recover_result"}:
                    def check_session():
                        if self.load_session() != session:
                            raise GameDevBridgeError("account_required", "The Loomis session changed.")

                    result = bridge_reply(getattr(workspace, action), *args, check_session)
                else:
                    result = bridge_reply(getattr(workspace, action), *args)
            # A build already underway can finish to its original owner's disk,
            # but no result or path may be returned to a different session.
            return result if self.load_session() == session else denied
        except GameDevBridgeError as error:
            return {"ok": False, "code": error.code, "error": str(error)}
        except OSError:
            return denied

    def _select_game_dev_file(self, kind):
        import webview

        file_dialog = getattr(webview, "FileDialog", None)
        dialog_type = file_dialog.OPEN if file_dialog is not None else webview.OPEN_DIALOG
        if kind == "directory":
            dialog_type = file_dialog.FOLDER if file_dialog is not None else webview.FOLDER_DIALOG
        file_types = {
            "godot": ("Godot editor (*.exe)",) if sys.platform == "win32" else ("Godot editor (*)",),
            "studio": ("Roblox Studio (*.exe)",),
            "luau": ("Luau compiler (*.exe)",),
            "unity": ("Unity Editor (*.exe)",),
            "unreal": ("Unreal Editor (*.exe)",),
            "background": ("PNG background (*.png)",),
            "checkpoint_sound": ("WAV checkpoint sound (*.wav)",),
            "material": ("All files (*.*)",),
        }
        try:
            # WinForms in pywebview 6.2.1 reads os.environ["HOMEPATH"]
            # before its own error handler if the directory is omitted.
            paths = self._window.create_file_dialog(
                dialog_type, directory=str(Path.home()), allow_multiple=kind == "material",
                **({"file_types": file_types[kind]} if kind != "directory" else {}),
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            raise GameDevBridgeError("file_picker_failed", "The system file picker could not open.") from None
        if isinstance(paths, str):
            return paths or None
        if kind == "material":
            # Other native actions (editor, directory, asset) still consume one path.
            return paths or None
        return paths[0] if paths else None

    def game_dev_bootstrap(self, catalog_only=False):
        return self._game_dev_call("bootstrap", catalog_only)

    def game_dev_create_workspace(self, title, engine, ids, location=None, dimension=None):
        return self._game_dev_call("create_workspace", title, engine, ids, location, dimension)

    def game_dev_choose_location(self):
        return self._game_dev_call("choose_location")

    def game_dev_editor_environment(self, engine):
        return self._game_dev_call("editor_environment", engine)

    def game_dev_select_additional_editor(self, engine):
        return self._game_dev_call("select_additional_editor", engine)

    def game_dev_workspace_action(self, game_id, action, title=None, delete_files=False, delete_token=None):
        return self._game_dev_call("workspace_action", game_id, action, title, delete_files, delete_token)

    def game_dev_workspace(self, game_id):
        return self._game_dev_call("workspace", game_id)

    def game_dev_save_workspace(self, game_id, brief, ids, drafts=None):
        return self._game_dev_call("save_workspace", game_id, brief, ids, drafts)

    def game_dev_note(self, game_id, action, note_id=None, text=None):
        return self._game_dev_call("note", game_id, action, note_id, text)

    def game_dev_material(self, game_id, parent, action, name=None):
        return self._game_dev_call("material", game_id, parent, action, name)

    def game_dev_reveal_materials(self, game_id):
        return self._game_dev_call("reveal_materials", game_id)

    def game_dev_catalog(self):
        return self._game_dev_call("catalog")

    def game_dev_source_changes(self, game_id, revision_id):
        return self._game_dev_call("source_changes", game_id, revision_id)

    def game_dev_source_preview(self, game_id, revision_id):
        return self._game_dev_call("source_preview", game_id, revision_id)

    def game_dev_history(self, game_id):
        return self._game_dev_call("history", game_id)

    def game_dev_plan_get(self, game_id):
        return self._game_dev_call("plan_get", game_id)

    def game_dev_plan_start(self, game_id, options):
        return self._game_dev_call("plan_start", game_id, options)

    def game_dev_plan_approve(self, game_id, request_id, digest):
        return self._game_dev_call("plan_approve", game_id, request_id, digest)

    def game_dev_stats(self, game_id):
        return self._game_dev_call("stats", game_id)

    def game_dev_progress(self, game_id):
        return self._game_dev_call("progress", game_id)

    def game_dev_restore_save(self, game_id, revision_id):
        return self._game_dev_call("restore_save", game_id, revision_id)

    def game_dev_select_godot(self):
        return self._game_dev_call("select_godot")

    def game_dev_select_studio(self):
        return self._game_dev_call("select_studio")

    def game_dev_open_studio(self, game_id, revision_id):
        return self._game_dev_call("open_studio", game_id, revision_id)

    def game_dev_reveal(self, game_id, revision_id):
        return self._game_dev_call("reveal", game_id, revision_id)

    def game_dev_select_asset(self, role):
        return self._game_dev_call("select_asset", role)

    def game_dev_check_scripts(self, game_id, revision):
        return self._game_dev_call("check_scripts", game_id, revision)

    def game_dev_repair_scripts(self, game_id, revision, ticket):
        return self._game_dev_call("repair_scripts", game_id, revision, ticket)

    def game_dev_generate(self, options):
        return self._game_dev_call("generate", options)

    def game_dev_models(self):
        return self._game_dev_call("models")

    def game_dev_check_team(self, options):
        return self._game_dev_call("probe_team", options)

    def game_dev_check_model(self, preset_id):
        return self._game_dev_call("probe_model", preset_id)

    def game_dev_resume_design(self, retry=False):
        return self._game_dev_call("resume_design", retry is True)

    def game_dev_hold_result(self, request_id):
        return self._game_dev_call("hold_result", request_id)

    def game_dev_recover_result(self, game_id):
        return self._game_dev_call("recover_result", game_id)

    def game_dev_publish_result(self, game_id):
        return self._game_dev_call("publish_result", game_id)

    def game_dev_dismiss_design(self):
        return self._game_dev_call("dismiss_design")

    def game_dev_save_guidance(self, request_id, text):
        return self._game_dev_call("save_guidance", request_id, text)

    def game_dev_apply_guidance(self, request_id):
        return self._game_dev_call("apply_guidance", request_id)

    def game_dev_clear_guidance(self, request_id):
        return self._game_dev_call("clear_guidance", request_id)

    def game_dev_open(self, game_id, revision_id):
        return self._game_dev_call("open", game_id, revision_id)

    def game_dev_export_roblox(self, game_id, revision_id):
        return self._game_dev_call("export_roblox", game_id, revision_id)


def set_dark_title_bar(window) -> None:
    from ctypes import byref, c_int, windll
    from ctypes.wintypes import HWND

    hwnd = HWND(window.native.Handle.ToInt64())
    enabled = c_int(1)
    set_attribute = windll.dwmapi.DwmSetWindowAttribute
    if set_attribute(hwnd, 20, byref(enabled), 4) != 0:
        set_attribute(hwnd, 19, byref(enabled), 4)


def set_windows_icon(window) -> None:
    from ctypes import windll
    from ctypes.wintypes import HWND, LPARAM, UINT, WPARAM
    from System import Action
    from System.Drawing import Icon

    def configure():
        hwnd = window.native.Handle.ToInt64()
        send_message = windll.user32.SendMessageW
        send_message.argtypes = (HWND, UINT, WPARAM, LPARAM)
        send_message.restype = LPARAM
        wm_seticon = 0x0080
        icons = tuple(Icon(str(ICON_PATH), size, size) for size in (16, 32))
        for kind, icon in enumerate(icons):  # ICON_SMALL, ICON_BIG
            send_message(hwnd, wm_seticon, kind, icon.Handle.ToInt64())
        window._taskbar_icons = icons

    window.native.Invoke(Action(configure))


def enable_workspace_popup(window, origin: str) -> None:
    from System import Action

    def configure():
        browser = window.native.browser
        control = getattr(browser.webview, "CoreWebView2", None)
        if control is None or getattr(browser, "_loomis_popup_handler", None):
            return

        def open_window(sender, args):
            target = urlsplit(str(args.get_Uri()))
            if (f"{target.scheme}://{target.netloc}" == origin
                    and target.path == "/"
                    and parse_qs(target.query).get("popout") == ["workspace"]):
                # Let WebView2 create the popup with its same-origin opener.
                return
            browser.on_new_window_request(sender, args)

        control.NewWindowRequested -= browser.on_new_window_request
        control.NewWindowRequested += open_window
        browser._loomis_popup_handler = open_window

        def guarded_message(sender, args):
            try:
                raw = str(args.get_WebMessageAsJson())
            except Exception:
                browser.on_script_notify(sender, args)
                return
            if game_dev_message_allowed(raw, lambda: str(args.get_Source()), origin):
                browser.on_script_notify(sender, args)

        browser.webview.WebMessageReceived -= browser.on_script_notify
        browser.webview.WebMessageReceived += guarded_message
        browser._loomis_game_dev_message_handler = guarded_message

    window.native.Invoke(Action(configure))


def server_ready(url: str) -> bool:
    try:
        with build_opener(ProxyHandler({})).open(f"{url}/health", timeout=1) as response:
            return json.load(response).get("status") == "ok"
    except (OSError, URLError, ValueError, AttributeError):
        return False


def next_free_port() -> int:
    for port in range(8000, 65536):
        with socket.socket() as probe:
            if sys.platform == "win32":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("No free local port for Loomis.")


def runtime_load_help(root: Path) -> str:
    """Explain a pythonnet startup failure without changing Windows trust settings."""
    dll = root / "pythonnet" / "runtime" / "Python.Runtime.dll"
    if not dll.is_file():
        return ("В папке Loomis нет Python.Runtime.dll. Распакуйте весь архив в новую "
                "локальную папку вместе с каталогом _internal. Не скачивайте DLL отдельно.")
    try:
        zone = Path(str(dll) + ":Zone.Identifier").read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        zone = ""
    if any(line.strip() in {"ZoneId=3", "ZoneId=4"} for line in zone.splitlines()):
        return ("Windows пометила Python.Runtime.dll как загруженную из интернета. "
                "Эта метка может мешать запуску. Проверьте источник и SHA-256 исходного ZIP. "
                "Только если доверяете архиву и сумма совпадает, откройте его свойства, "
                "выберите «Разблокировать» и заново распакуйте весь ZIP в новую локальную папку.")
    return ("Не удалось загрузить Python.Runtime.dll. Проверьте целостность ZIP и распакуйте его "
            "в новую локальную папку. Если ошибка повторится, сообщите версию Windows и код "
            "Python.Runtime.Loader.Initialize. Не отключайте защиту Windows.")


def start_desktop(webview, windows_bundle):
    try:
        webview.start(private_mode=True, icon=str(ICON_PATH))
    except RuntimeError as exc:
        if not windows_bundle or "Failed to resolve Python.Runtime.Loader.Initialize" not in str(exc):
            raise
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, runtime_load_help(ASSET_ROOT), WINDOW_TITLE, 0x10)
        raise SystemExit(1) from None


def configure_webview_runtime(webview, root: Path) -> None:
    """Use the verified fixed runtime shipped with both Windows packages."""
    runtime = root / "WebView2"
    for name in ("msedgewebview2.exe", "msedge.dll", "icudtl.dat", "resources.pak"):
        if not (runtime / name).is_file():
            raise FileNotFoundError(name)
    webview.settings["WEBVIEW2_RUNTIME_PATH"] = str(runtime)


def backend_startup_error(details: str, returncode: int | None) -> str:
    # Normalize signed/unsigned STATUS_NO_MEMORY and STATUS_COMMITMENT_LIMIT.
    if (((returncode or 0) & 0xFFFFFFFF) in {0xC0000017, 0xC000012D}
            or any(marker in details for marker in (
                "OpenBLAS error: Memory allocation", "MemoryError", "WinError 1455]",
                "WinError 8]", "WinError 14]", "STATUS_COMMITMENT_LIMIT"))):
        return ("Для запуска Loomis не хватило памяти. Закройте неиспользуемые приложения "
                "или остановите локальные модели и запустите Loomis снова.")
    return "Встроенный сервер Loomis не запустился." + (f"\n{details}" if details else "")


def main() -> None:
    import webview

    webview.settings["ALLOW_DOWNLOADS"] = True
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(f"3xstar.{PROFILE_FOLDER}.Desktop.1")
        if FROZEN:
            try:
                configure_webview_runtime(webview, ASSET_ROOT)
            except FileNotFoundError:
                ctypes.windll.user32.MessageBoxW(
                    None, "В сборке Loomis отсутствуют файлы WebView2. Распакуйте архив полностью "
                    "в новую папку или повторите установку Loomis.", WINDOW_TITLE, 0x10)
                raise SystemExit(1) from None
        else:
            prepare_windows_icon()
    server = None
    stderr_log = NamedTemporaryFile(prefix="loomis-backend-", suffix=".log", delete=False)
    stderr_path = Path(stderr_log.name)
    try:
        with TemporaryDirectory(prefix="loomis-desktop-") as directory:
            port_file = Path(directory) / "port"
            port = next_free_port()
            env = {
                **os.environ,
                "LOOMIS_DESKTOP_CHILD": "1",
                "LOOMIS_DESKTOP_EMBEDDED": "1",
                "LOOMIS_DESKTOP_PORT_FILE": str(port_file),
                "PYTHONIOENCODING": "utf-8",
            }
            env["LOOMIS_PORT"] = str(port)
            command = [sys.executable, "--loomis-backend"] if FROZEN else [
                sys.executable, "-m", "backend.main",
            ]
            env["LOOMIS_DESKTOP_STDERR"] = str(stderr_path)
            try:
                server = subprocess.Popen(
                    command,
                    cwd=ROOT,
                    stdin=subprocess.PIPE,
                    # Explorer may not supply a stdout handle to a windowed EXE.
                    # Pass the stream initialized above so Uvicorn can log safely.
                    stdout=sys.stdout if FROZEN else None,
                    stderr=stderr_log,
                    env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
            except OSError as exc:
                if not (FROZEN and sys.platform == "win32" and getattr(exc, "winerror", None) in {8, 14, 1455}):
                    raise
                ctypes.windll.user32.MessageBoxW(None, backend_startup_error("", 0xC0000017), WINDOW_TITLE, 0x10)
                raise SystemExit(1) from None
            deadline = monotonic() + 45
            while True:
                if server.poll() is not None or monotonic() >= deadline:
                    if sys.platform == "win32" and server.returncode == 73:
                        ctypes.windll.user32.MessageBoxW(
                            None, "Loomis уже работает с этим профилем. Вернитесь в открытое окно. "
                            "Если вы только что закрыли его, подождите несколько секунд.",
                            WINDOW_TITLE, 0x40)
                        return
                    details = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
                    message = backend_startup_error(details, server.returncode)
                    if FROZEN and sys.platform == "win32":
                        ctypes.windll.user32.MessageBoxW(None, message, WINDOW_TITLE, 0x10)
                        raise SystemExit(1)
                    raise RuntimeError(message)
                if bound_port := read_desktop_port(port_file):
                    url = f"http://127.0.0.1:{bound_port}"
                    if server_ready(url):
                        break
                sleep(0.25)
        # Load the FastAPI-mounted UI on the same origin as the API and WebSocket.
        api = DesktopAPI(desktop_origin=url)
        window = webview.create_window(
            WINDOW_TITLE, f"{url}/?v={int(time())}&desktop=1", width=1280, height=820, min_size=(820, 620),
            background_color="#09090b", js_api=api,
        )
        api._window = window
        window.events.closing += lambda: api._guard_close(url)
        if sys.platform == "win32":
            window.events.shown += lambda: set_dark_title_bar(window)
            window.events.loaded += lambda: set_windows_icon(window)
            window.events.loaded += lambda: enable_workspace_popup(window, url)
        start_desktop(webview, FROZEN and sys.platform == "win32")
    finally:
        if server is not None and server.poll() is None:
            server.stdin.close()
            try:
                server.wait(timeout=12)
            except subprocess.TimeoutExpired:
                server.terminate()
                server.wait()
        stderr_log.close()
        stderr_path.unlink(missing_ok=True)


if __name__ == "__main__":
    if FROZEN and sys.argv[1:] == ["--loomis-backend"]:
        os.chdir(ROOT)
        # NumPy is needed for audio only. Eager OpenBLAS initialization can
        # exhaust the Windows commit limit before the health endpoint exists.
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
        try:
            from backend.main import run

            run()
        except Exception:
            import traceback

            traceback.print_exc()
            sys.exit(1)
    else:
        main()
