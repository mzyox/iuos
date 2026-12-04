"""Project upstream session events into the desktop's chat records."""

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from time import monotonic
from uuid import uuid4

from .dsh_transport import DshRpcError, DshTransport


def wait_for_sdk(initialization):
    try:
        result = initialization.result(timeout=30)
    except TimeoutError as exc:
        raise DshRpcError("DeepSeek Harness 初始化超时，请检查模型服务连接后重试。") from exc
    if not isinstance(result, dict) or not isinstance(result.get("serverInfo"), dict):
        raise DshRpcError("DeepSeek Harness 初始化响应无效。")


def resume_session(sdk, session_id):
    try:
        sdk.request("session/resume", {"sessionId": session_id}).result(timeout=10)
    except DshRpcError as exc:
        message = str(exc).lower()
        if not any(term in message for term in ("already open", "not found", "does not exist", "missing")):
            raise


def timestamp():
    return datetime.now(UTC).isoformat()


def message(role, content):
    return {"id": uuid4().hex, "role": role, "content": content, "created_at": timestamp()}


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_suffix(".new")
    scratch.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    scratch.replace(path)


def content_text(content, types=("text",)):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    texts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") in types:
            text = block.get("thinking") or block.get("text")
            if isinstance(text, str):
                texts.append(text)
    return "".join(texts)


def reason_error(reason):
    if isinstance(reason, dict):
        kind, detail = reason.get("kind"), reason.get("message") or reason.get("error")
        if kind in ("completed", "success", "end_turn", "stop"):
            return None
        if isinstance(detail, dict):
            detail = detail.get("message")
        return str(detail or kind or "DeepSeek Harness 对话失败。")
    return reason if isinstance(reason, str) and reason not in ("completed", "success", "end_turn", "stop", "") else None


def _join_blocks(existing, addition):
    if not addition:
        return existing
    if not existing:
        return addition
    return f"{existing}\n\n{addition}"


def elapsed_ms(start):
    return round((monotonic() - start) * 1000)


@dataclass(slots=True)
class ChatTurn:
    message: dict
    resume: bool
    started: float = field(default_factory=monotonic)
    transport: DshTransport | None = None
    sent: bool = False
    active: bool = False
    command_id: str | None = None
    awaiting_idle: bool = False
    tools_started: dict = field(default_factory=dict)

    def apply(self, event_type, data):
        if event_type == "assistant/message":
            content = data["message"].get("content") if isinstance(data.get("message"), dict) else None
            text = content_text(content, ("text",))
            thought = content_text(content, ("thinking", "reasoning"))
            if thought:
                self.message["thinking"] = _join_blocks(self.message["thinking"], thought)
            if text:
                if self.message["content"] and self.message["tool_steps"]:
                    self.message["thinking"] = _join_blocks(self.message["thinking"], self.message["content"])
                    self.message["content"] = text
                else:
                    self.message["content"] = _join_blocks(self.message["content"], text)
            return bool(text or thought)
        if event_type == "command/run":
            self.command_id = data.get("commandId")
        if event_type == "tool/call":
            call_id = data.get("callId")
            if not isinstance(call_id, str) or call_id in self.tools_started:
                return False
            self.tools_started[call_id] = monotonic()
            self.message["tool_steps"].append({
                "call_id": call_id, "name": data.get("name", ""), "arguments": data.get("arguments", ""),
                "status": "running",
            })
            return True
        if event_type == "tool/result":
            return self._tool_result(data)
        return False

    def _tool_result(self, data):
        result = data.get("message")
        if not isinstance(result, dict):
            return False
        call_id = result.get("toolCallId") or result.get("callId")
        for step in self.message["tool_steps"]:
            if step["call_id"] == call_id:
                error = data.get("error")
                preview = content_text(result.get("content"))
                if not preview and isinstance(error, dict):
                    preview = str(error.get("message", ""))
                step.update(status="error" if result.get("isError") or error else "completed",
                            latency_ms=elapsed_ms(self.tools_started[call_id]), result_preview=preview[:800])
                return True
        return False

    def apply_completion(self, final_response, error):
        response = content_text(final_response) if not self.message["content"] else ""
        if response:
            self.message["content"] = response
        if error:
            self.message.setdefault("error", error)
        return bool(response or error)

    def finish(self, error):
        self.message.update(streaming=False, latency_ms=elapsed_ms(self.started))
        if error:
            self.message["error"] = error
        for step in self.message["tool_steps"]:
            if step["status"] == "running":
                step.update(status="error", latency_ms=elapsed_ms(self.tools_started[step["call_id"]]),
                            result_preview=error[:800] if error else "")


class ChatHistory:
    def __init__(self, state_dir, events):
        self._path = state_dir / "chat_sessions.json"
        self._events = events
        self.finished = {}
        self.load_error = False
        try:
            records = read_json(self._path, [])
            self.sessions = {session["id"]: session for session in records[:50]}
            self._recover_interrupted()
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            self.sessions = {}
            self.load_error = True

    def _recover_interrupted(self):
        for session in self.sessions.values():
            if session["status"] == "running":
                session["status"] = "idle"
                session["messages"][-1].update(streaming=False, error="上次 DeepSeek Harness 对话已中断。")
                for step in session["messages"][-1].get("tool_steps", ()):
                    if step["status"] == "running":
                        step["status"] = "error"

    def _ordered(self, sessions):
        return sorted(sessions.values(), key=lambda item: item["updated_at"], reverse=True)

    def list(self):
        return deepcopy(self._ordered(self.sessions))

    def snapshot(self, session_id):
        return deepcopy(self.sessions[session_id])

    def _save(self, sessions):
        write_json(self._path, self._ordered(sessions))

    def create(self, title):
        if not isinstance(title, str):
            raise ValueError("title 必须是字符串。")
        title.encode("utf-8")
        now = timestamp()
        session = {
            "id": uuid4().hex, "title": title.strip() or "新对话", "status": "idle",
            "created_at": now, "updated_at": now, "messages": [],
        }
        sessions = dict(self.sessions)
        evicted = None
        if len(sessions) >= 50:
            idle = [record for record in self._ordered(sessions) if record["status"] == "idle"]
            if not idle:
                raise ValueError("当前 50 个会话均在运行。")
            evicted = idle[-1]["id"]
            del sessions[evicted]
        sessions[session["id"]] = session
        self._save(sessions)
        self.sessions = sessions
        self.finished.pop(evicted, None)
        return deepcopy(session)

    def delete(self, session_id):
        if self.sessions[session_id]["status"] == "running":
            raise ValueError("无法删除运行中的会话。")
        sessions = dict(self.sessions)
        del sessions[session_id]
        self._save(sessions)
        self.sessions = sessions
        self.finished.pop(session_id, None)

    def begin(self, session_id, text):
        session = self.sessions[session_id]
        if session["status"] == "running":
            raise ValueError("此会话正在运行。")
        assistant = message("assistant", "")
        assistant.update(thinking="", streaming=True, tool_steps=[])
        started = {
            **session, "status": "running", "updated_at": timestamp(),
            "messages": [*session["messages"], message("user", text), assistant],
        }
        if not session["messages"] and session["title"] == "新对话":
            started["title"] = text.splitlines()[0][:60]
        sessions = {**self.sessions, session_id: started}
        self._save(sessions)
        self.sessions = sessions
        return self.publish(session_id), ChatTurn(assistant, bool(session["messages"]))

    def publish(self, session_id):
        snapshot = self.snapshot(session_id)
        self._events.publish("agent.event", {"session_id": session_id, "session": snapshot})
        return snapshot

    def complete(self, session_id, turn, error):
        turn.finish(error)
        self.finished[session_id] = turn
        self.sessions[session_id].update(status="idle", updated_at=timestamp())
        self.persist_and_publish(session_id)

    def persist_and_publish(self, session_id):
        try:
            self._save(self.sessions)
        finally:
            self.publish(session_id)
