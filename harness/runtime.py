"""AgentCore HTTP runtime container. Persistent state uses the configured AgentCore filesystem mount."""
import os
import uuid
import logging
import json
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

import boto3
from botocore.exceptions import ClientError
from deepseek_harness.errors import HarnessError

from shared.http_json import JsonHandler, runtime_session_id
from harness import personal, bedrock, documents, telemetry
from harness.agent import STATE, TURN_LOCK, checked_request, generate_role, run_turn, TurnTimeout


class Runtime(JsonHandler):
    def do_GET(self):
        if self.path == "/ping":
            return self.send_json(200, {"status": "HealthyBusy" if TURN_LOCK.locked() else "Healthy"})
        self.send_json(404, {})

    def do_POST(self):
        if self.path != "/invocations":
            return self.send_json(404, {})
        try:
            body = self.read_json()
            actor = str(uuid.UUID(body["actor"])) if "actor" in body else None
            if os.getenv("MEMORY_ID") and not actor: raise ValueError("Missing actor")
            action = body.get("action","chat")
            args = checked_request(body) if action=="chat" else None
            session_id = str(uuid.UUID(self.headers["X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"] or ""))
            if "conversationId" in body:
                logical_id = str(uuid.UUID(body["conversationId"]))
                if runtime_session_id(logical_id, body["runtimeRelease"]) != session_id:
                    raise ValueError("会话路由不一致。")
                session_id = logical_id
            if args and args[2] and session_id != args[2]:
                raise ValueError("会话编号不一致。")
        except (ValueError, TypeError, KeyError, AttributeError):
            return self.send_json(400, {"error": "请求或会话编号无效。"})
        if not TURN_LOCK.acquire(blocking=False):
            return self.send_json(409, {"error": "本会话还有请求正在运行。"})
        try:
            with self.chat_stream(action), telemetry.invocation(self.headers, action, session_id) as span:
                try:
                    return self.execute(body, action, args, actor, session_id)
                except HarnessError as exc:
                    telemetry.failed(span,type(exc).__name__)
                    logging.warning("Harness turn failed: %s",type(exc).__name__)
                    if action == "agents.generate":
                        return self.send_json(200, {"error":"模型未完成 Agent 生成，请重试。"})
                    return self.finish_chat({"error":str(exc) if isinstance(exc, TurnTimeout) else "本轮分析未完成，可在当前会话继续。"})
                except (FileNotFoundError, ValueError) as exc:
                    telemetry.failed(span,type(exc).__name__)
                    if action == "chat":
                        return self.finish_chat({"error":str(exc) if str(exc).startswith("Bedrock 调用") else "读取会话或资料失败，请在此会话重试。"})
                    message="文件或上传记录不存在，请刷新后重试。" if isinstance(exc,FileNotFoundError) else str(exc)
                    return self.send_json(200,{"error":message})
                except Exception as exc:
                    code = exc.response["Error"]["Code"] if isinstance(exc, ClientError) else type(exc).__name__
                    telemetry.failed(span, code)
                    logging.warning("Runtime request failed: %s", code)
                    if action == "chat":
                        return self.finish_chat({"error":"运行服务未完成本轮请求，可在当前会话继续。"})
                    return self.send_json(502, {"error":"运行服务未完成请求。"})
        finally:
            TURN_LOCK.release()

    @contextmanager
    def chat_stream(self, action):
        self.emit = None
        if action != "chat" or "text/event-stream" not in self.headers.get("Accept", ""):
            yield
            return
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.send_header("Cache-Control","no-store")
        self.end_headers()
        lock = threading.Lock()
        stopped = threading.Event()

        def emit(kind, value):
            with lock:
                if stopped.is_set():
                    return
                try:
                    frame = json.dumps({kind:value}, ensure_ascii=False)
                    self.wfile.write(("data: " + frame + "\n\n").encode())
                    self.wfile.flush()
                except OSError:
                    stopped.set()
                if kind == "result":
                    stopped.set()

        def heartbeat():
            while not stopped.wait(15):
                emit("heartbeat", True)

        self.emit = emit
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stopped.set()
            thread.join()
            self.emit = None

    def progress(self, stage, **details):
        if self.emit:
            self.emit("progress", {"stage":stage, **details})

    def finish_chat(self, result):
        if self.emit:
            return self.emit("result", result)
        return self.send_json(200, result)

    def model_key(self):
        if os.getenv("BEDROCK_MODEL"):
            return "runtime-iam"
        provider = os.getenv("DEEPSEEK_CREDENTIAL_PROVIDER")
        if provider:
            token = self.headers.get("WorkloadAccessToken")
            if not token:
                raise ValueError("Missing AgentCore workload identity")
            return boto3.client("bedrock-agentcore").get_resource_api_key(
                workloadIdentityToken=token, resourceCredentialProviderName=provider)["apiKey"]
        return os.environ["DEEPSEEK_API_KEY"]

    def execute(self, body, action, args, actor, session_id):
        if action == "conversation.purge":
            import shutil
            folder = STATE / str(uuid.UUID(actor)) / str(uuid.UUID(session_id))
            if folder.exists(): shutil.rmtree(folder)
            if os.getenv("MEMORY_ID"):
                c = boto3.client("bedrock-agentcore")
                scope = dict(memoryId=os.environ["MEMORY_ID"],actorId=actor,sessionId=session_id)
                events = [event["eventId"] for page in c.get_paginator("list_events").paginate(**scope,includePayloads=False)
                          for event in page.get("events",[])]
                for event in events:
                    try: c.delete_event(**scope,eventId=event)
                    except c.exceptions.ResourceNotFoundException: pass
            return self.send_json(200,{"deleted":session_id})
        if action in ("agents.list","agents.mentions","agents.generate","agents.save","agents.delete"):
            from harness import subagents
            try:
                if action == "agents.generate":
                    result = subagents.generate(STATE / actor, body, lambda source: generate_role(source, self.model_key()))
                else:
                    result = subagents.manage(STATE / actor, action, body)
            except ValueError as exc:
                return self.send_json(200, {"error":str(exc)})
            return self.send_json(200, result)
        if action.startswith("extensions."):
            from harness import registry
            return self.send_json(200,registry.manage(STATE/actor,action,body))
        if action.startswith("mcp.") and actor:
            from harness import mcp_connections
            return self.send_json(200,mcp_connections.manage(STATE/actor,action,body))
        if action.startswith("memory.") and action in ("memory.list","memory.save","memory.update","memory.delete"):
            return self.send_json(200,personal.memory(action,actor,os.environ["MEMORY_ID"],body))
        if action.startswith("projects."):
            from harness import projects
            return self.send_json(200,projects.manage(STATE/actor,action,body))
        if action.startswith("files."):
            folder=personal.notes_dir(STATE,actor)
            if action=="files.list":result={"files":documents.listing(folder)}
            elif action=="files.search":result={"files":documents.search(folder,body["text"])}
            elif action=="files.upload":result=documents.upload(folder,body)
            elif action in ("files.begin","files.part","files.finish"):result=documents.multipart(folder,action,body)
            elif action=="files.chunk":result=documents.chunk(folder,body)
            elif action=="files.read":result=documents.read(folder,body["id"],include_binary=True)
            elif action=="files.delete":
                path=documents.metadata_path(folder,body["id"])
                path.unlink(missing_ok=True)
                path.with_suffix(".bin").unlink(missing_ok=True)
                result={"deleted":True}
            else:raise ValueError("不支持的文件操作。")
            return self.send_json(200,result)
        if action != "chat": raise ValueError("Unknown action")
        model = None
        if os.getenv("BEDROCK_MODEL") and body.get("modelId"):
            from shared.bedrock_models import selected
            model = selected(body["modelId"])
        key = self.model_key()
        mid=os.getenv("MEMORY_ID")
        memories=[]
        memory_warning=""
        if mid:
            self.progress("memory")
            try:memories=personal.memory("memory.search",actor,mid,body)["records"]
            except Exception as exc:
                logging.warning("Memory retrieval: %s",type(exc).__name__)
                memory_warning="本次未能载入相关长期记忆。"
        project_info=""
        refs=[]
        if body.get("projectId"):
            from harness import projects
            project_info,refs=projects.context(STATE/actor,body["projectId"])
        self.progress("starting")
        response = run_turn(*args, api_key=key, session_id=session_id, model=model, actor=actor, memories=memories, inbox=body.get("inbox",[]), runtime_id=body.get("runtimeId",""), project_info=project_info, attachment_id=body.get("attachmentId"), progress=self.progress if self.emit else None)
        self.progress("saving")
        outcomes=response.pop("memoryToolResults",[])
        if refs:response["projectSources"]=refs
        if mid and not body.get("background"):
            try:personal.remember_turn(actor,session_id,mid,args[0],response["reply"],tools=outcomes,skip=bool({"update_memory","forget_memory"}.intersection(response["tools"])))
            except Exception as exc:
                logging.warning("Memory event: %s",type(exc).__name__)
                memory_warning+="本轮对话未写入自动记忆提取队列。"
        if memory_warning:response["memoryWarning"]=memory_warning
        return self.finish_chat(response)


if __name__ == "__main__":
    if os.getenv("BEDROCK_MODEL"): bedrock.start()
    ThreadingHTTPServer((os.getenv("BIND_ADDRESS", "127.0.0.1"), 8080), Runtime).serve_forever()
