"""Manage the upstream DeepSeek Harness SDK for desktop chat sessions."""

from dataclasses import asdict, replace
import os
from pathlib import Path
from threading import Lock, Thread, current_thread

from .dsh_config import AgentConfig, _PROVIDERS
from .dsh_chat import ChatHistory, read_json, reason_error, resume_session, wait_for_sdk, write_json
from .dsh_transport import DshRpcError, DshTransport, dsh_command


_KEY_ENV = {"deepseek": "DEEPSEEK_API_KEY", "custom": "IUOS_LLM_API_KEY"}
_EXITED = "DeepSeek Harness 进程意外退出，请重试。"


class DshSdkBridge:
    def __init__(self, state_dir, workspace_root, events, mcp_url_getter, *,
                 process_factory=None, redacted_env=(), config_file=None):
        self._state_dir = Path(state_dir).resolve()
        self.workspace_root = Path(workspace_root).resolve()
        self._mcp_url_getter = mcp_url_getter
        self._mcp_url = None
        self._factory = process_factory
        self._redacted_env = frozenset(redacted_env)
        self._path = Path(config_file) if config_file is not None else self._state_dir / "agent_config.json"
        self._error = None
        try:
            data = read_json(self._path, {})
            self._config = AgentConfig(**{key: data[key] for key in asdict(AgentConfig()) if key in data})
            self._config.validate()
        except (TypeError, ValueError, OSError):
            self._config = AgentConfig()
            self._error = "无法读取 DeepSeek Harness 配置，请重新保存模型设置。"
        if not self._config.api_key:
            self._config = replace(self._config, api_key=os.environ.get(_KEY_ENV[self._config.provider_mode], ""))
        self._history = ChatHistory(self._state_dir, events)
        if self._history.load_error:
            self._error = "无法读取 DeepSeek Harness 会话记录。"
        self._lock = Lock()
        self._lifecycle = Lock()
        self._sdks = {}
        self._turns = {}
        self._workers = set()
        self._closed = False

    def set_mcp_url(self, url):
        with self._lock: self._mcp_url = url

    def _command(self):
        return dsh_command() or (["dsh"] if self._factory is not None else None)

    def public_config(self) -> dict:
        with self._lock:
            values = asdict(self._config)
            key = values.pop("api_key")
            if key:
                for name in ("base_url", "model"):
                    values[name] = values[name].replace(key, "••••")
            return dict(values, has_api_key=bool(key), dsh_available=self._command() is not None,
                        api_key_masked=("••••" + (key[-4:] if len(key) > 8 else "")) if key else "",
                        dsh_running=any(sdk.running for sdk in self._sdks), dsh_error=self._error)

    def update_config(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or type(payload.get("clear_api_key", False)) is not bool:
            raise ValueError("模型配置必须是 JSON 对象，clear_api_key 必须是布尔值。")
        with self._lifecycle:
            with self._lock:
                if self._closed:
                    raise RuntimeError("DeepSeek Harness 已关闭。")
                updates = {name: payload[name] for name in asdict(self._config) if name in payload}
                if updates.get("api_key") == "" and not payload.get("clear_api_key", False):
                    updates.pop("api_key")
                config = replace(self._config, **updates)
                config.validate()
                write_json(self._path, asdict(config))
                self._config = config
                self._error = None
                sdks = self._detach("模型设置已更新，请重新发送消息。")
            for sdk in sdks:
                sdk.close()
        return self.public_config()

    def cancel_session(self, session_id: str) -> dict:
        with self._lifecycle:
            with self._lock:
                if self._history.sessions[session_id]["status"] == "idle":
                    return self._history.snapshot(session_id)
                turn = self._turns.get(session_id)
                sdk = turn.transport if turn is not None else None
                if session_id in self._turns:
                    self._complete(session_id, "已取消本次生成。")
                if sdk is not None and not any(other.transport is sdk for other in self._turns.values()):
                    self._sdks.pop(sdk, None)
                else:
                    sdk = None
                session = self._history.snapshot(session_id)
            if sdk is not None:
                sdk.close()
        return session

    def list_sessions(self):
        with self._lock: return self._history.list()

    def create_session(self, title=""):
        with self._lock: return self._history.create(title)

    def delete_session(self, session_id):
        with self._lock: self._history.delete(session_id)

    def send_message(self, session_id, text):
        if not isinstance(text, str) or not text.strip():
            raise ValueError("请输入消息。")
        text = text.strip()
        text.encode("utf-8")
        with self._lock:
            if self._closed:
                raise RuntimeError("DeepSeek Harness 已关闭。")
            if session_id is not None and session_id not in self._history.sessions:
                raise KeyError(session_id)
            if session_id is not None and session_id in self._turns:
                raise ValueError("此会话正在运行。")
            if not self._config.api_key:
                raise RuntimeError("请先在模型设置中填写 API 密钥，再发送消息。")
            if session_id is None:
                session_id = self._history.create("")["id"]
            session, turn = self._history.begin(session_id, text)
            self._turns[session_id] = turn
            worker = Thread(target=self._query, args=(session_id, turn, text), daemon=True,
                            name=f"iuos-dsh-query-{session_id}")
            self._workers.add(worker)
            worker.start()
            return session

    def _launch(self):
        command = self._command()
        if command is None:
            raise DshRpcError("未找到 DeepSeek Harness。请安装 @deepseek-ai/dsh 并将 dsh 加入 PATH。")
        config = self._config
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("IUOS_") and key not in _KEY_ENV.values() and key not in self._redacted_env}
        env.update(DSH_HOME=str(self._state_dir / "dsh-home"), IUOS_MCP_URL=self._mcp_url or self._mcp_url_getter())
        env[_KEY_ENV[config.provider_mode]] = config.api_key
        command = [*command, "--profile", "sdk", "--patch", "dsh/cordis.patch.yml"]
        if config.provider_mode == "custom":
            patch = self._state_dir / "dsh-model.patch.yml"
            patch.write_text(config.custom_patch(), encoding="utf-8")
            command += ["--patch", str(patch)]
        sdk = DshTransport(command, self.workspace_root, env, self._notification, self._exited, self._factory)
        sdk.start()
        try:
            init = sdk.request("initialize", {
                "cwd": str(self.workspace_root), "provider": _PROVIDERS[config.provider_mode], "model": config.model,
            })
        except DshRpcError:
            sdk.close()
            raise
        with self._lock:
            self._sdks[sdk], self._error = init, None
        return sdk

    def _transport(self, session_id, turn):
        with self._lifecycle:
            with self._lock:
                if self._turns.get(session_id) is not turn:
                    return None
                busy = {other.transport for other in self._turns.values() if other is not turn and other.transport}
                prev = self._history.finished.get(session_id)
                preferred = prev.transport if prev and prev.transport in self._sdks else None
                sdk = next((item for item in ([preferred] if preferred else []) + list(self._sdks)
                            if item not in busy and item.running), None)
                stale = [item for item in tuple(self._sdks) if item not in busy and not item.running]
                for dead in stale:
                    self._sdks.pop(dead, None)
            for dead in stale:
                dead.close()
            if sdk is None:
                sdk = self._launch()
            with self._lock:
                if self._turns.get(session_id) is not turn: return None
                turn.transport, initialization = sdk, self._sdks.get(sdk)
        try:
            wait_for_sdk(initialization)
        except (DshRpcError, TimeoutError):
            with self._lifecycle:
                with self._lock:
                    if sdk not in self._sdks: raise
                    self._sdks.pop(sdk, None)
                sdk.close()
            raise
        return sdk

    def _query(self, session_id, turn, text):
        try:
            sdk = self._transport(session_id, turn)
            if sdk is None:
                return
            with self._lock:
                if self._turns.get(session_id) is not turn:
                    return
                previous = self._history.finished.get(session_id)
                resume = turn.resume and (previous is None or previous.transport is not sdk or not previous.sent)
            if resume:
                resume_session(sdk, session_id)
            with self._lock:
                if self._turns.get(session_id) is not turn:
                    return
                turn.sent = True
            sdk.request("session/query", {
                "sessionId": session_id, "contentBlocks": [{"type": "text", "text": text}],
            }).result()
        except (DshRpcError, TimeoutError, OSError, ValueError) as exc:
            with self._lock:
                if self._turns.get(session_id) is turn:
                    self._error = self._safe_error(str(exc)) if isinstance(exc, DshRpcError) else (
                        "DeepSeek Harness 请求超时。" if isinstance(exc, TimeoutError)
                        else "无法启动 DeepSeek Harness，请检查安装和工作区权限。"
                    )
                    self._complete(session_id, self._error)
        finally:
            with self._lock:
                self._workers.discard(current_thread())

    def _safe_error(self, error):
        key = self._config.api_key
        return (error.replace(key, "••••") if key else error)[:800] if error else None

    def _complete(self, session_id, error=None):
        turn = self._turns.pop(session_id)
        try:
            self._history.complete(session_id, turn, self._safe_error(error))
        except OSError:
            self._error = "无法保存 DeepSeek Harness 会话。"

    def _notification(self, sdk, method, params):
        if not isinstance(params, dict) or not isinstance(session_id := params.get("sessionId"), str):
            return
        with self._lock:
            if sdk not in self._sdks:
                return
            turn = self._turns.get(session_id)
            if turn is not None and (turn.transport is not sdk or not turn.sent):
                turn = None
            previous = self._history.finished.get(session_id)
            if previous is not None and previous.transport is not sdk:
                previous = None
            if method == "session.query.completed":
                self._query_completed(session_id, turn, previous, params)
            elif method == "session.status":
                if params.get("status") == "idle":
                    awaiting_idle = previous is not None and previous.awaiting_idle
                    if awaiting_idle:
                        previous.awaiting_idle = False
                    if turn is not None and (turn.active or not awaiting_idle):
                        self._complete(session_id)
                elif turn is not None and params.get("status") == "running":
                    turn.active = True
            elif method == "session.event" and turn is not None:
                event = params.get("event")
                if isinstance(event, dict) and isinstance(data := event.get("data"), dict):
                    event_type = event.get("type")
                    if event_type == "turn/end":
                        turn.awaiting_idle = True
                        self._complete(session_id, reason_error(data.get("reason")))
                    elif turn.apply(event_type, data):
                        turn.active = True
                        self._history.publish(session_id)
                    elif event_type == "session.query.completed":
                        self._query_completed(session_id, turn, previous, data)

    def _query_completed(self, session_id, turn, previous, params):
        command = params.get("commandId")
        target = turn or previous
        if command:
            target = next((item for item in (turn, previous) if item and item.command_id == command), None)
        if target is None:
            return
        error = self._safe_error(reason_error(params.get("finishReason")))
        changed = target.apply_completion(params.get("finalResponse"), error)
        if target is turn:
            self._complete(session_id, error)
        elif changed:
            try:
                self._history.persist_and_publish(session_id)
            except OSError:
                self._error = "无法保存 DeepSeek Harness 会话。"


    def _exited(self, sdk):
        with self._lock:
            if self._sdks.pop(sdk, None) is None:
                return
            self._error = _EXITED
            for session_id, turn in tuple(self._turns.items()):
                if turn.transport is sdk:
                    self._complete(session_id, _EXITED)

    def _detach(self, reason):
        sdks = tuple(self._sdks)
        self._sdks.clear()
        for session_id in tuple(self._turns):
            self._complete(session_id, reason)
        return sdks

    def close(self):
        with self._lifecycle:
            with self._lock:
                self._closed = True
                sdks, workers = self._detach("DeepSeek Harness 已关闭。"), tuple(self._workers)
            for sdk in sdks:
                sdk.close()
        for worker in workers:
            worker.join(timeout=1)
