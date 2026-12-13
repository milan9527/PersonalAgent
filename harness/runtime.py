"""AgentCore HTTP runtime container. Persistent state uses the configured AgentCore filesystem mount."""
import os
import uuid
import logging
from http.server import ThreadingHTTPServer

import boto3
from botocore.exceptions import ClientError
from deepseek_harness.errors import HarnessError

from http_json import JsonHandler, runtime_session_id
from harness import personal, bedrock, documents, telemetry
from harness.agent import STATE, TURN_LOCK, checked_request, run_turn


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
            with telemetry.invocation(self.headers, action, session_id) as span:
                try:
                    return self.execute(body, action, args, actor, session_id)
                except HarnessError as exc:
                    # The Harness may have executed tools already. Return a job
                    # error so the transport does not automatically replay it.
                    telemetry.failed(span,type(exc).__name__)
                    logging.warning("Harness turn failed: %s",type(exc).__name__)
                    return self.send_json(200,{"error":"本轮对话未完成，可在当前会话中重试。"})
                except (FileNotFoundError, ValueError) as exc:
                    if action=="chat":raise
                    telemetry.failed(span,type(exc).__name__)
                    message="文件或上传记录不存在，请刷新后重试。" if isinstance(exc,FileNotFoundError) else str(exc)
                    return self.send_json(200,{"error":message})
                except Exception as exc:
                    code = exc.response["Error"]["Code"] if isinstance(exc, ClientError) else type(exc).__name__
                    telemetry.failed(span, code)
                    logging.warning("Runtime request failed: %s", code)
                    return self.send_json(502, {"error": "Harness 未完成请求，请检查模型和运行日志。"})
        finally:
            TURN_LOCK.release()

    def execute(self, body, action, args, actor, session_id):
        if action.startswith("extensions."):
            from harness import registry
            return self.send_json(200,registry.manage(STATE/actor,action,body))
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
        provider = os.getenv("DEEPSEEK_CREDENTIAL_PROVIDER")
        if os.getenv("BEDROCK_MODEL"):
            key="runtime-iam"
        elif provider:
            token = self.headers.get("WorkloadAccessToken")
            if not token:
                raise ValueError("Missing AgentCore workload identity")
            key = boto3.client("bedrock-agentcore").get_resource_api_key(
                workloadIdentityToken=token, resourceCredentialProviderName=provider)["apiKey"]
        else:
            key = os.environ["DEEPSEEK_API_KEY"]
        mid=os.getenv("MEMORY_ID")
        memories=[]
        memory_warning=""
        if mid:
            try:memories=personal.memory("memory.search",actor,mid,body)["records"]
            except Exception as exc:
                logging.warning("Memory retrieval: %s",type(exc).__name__)
                memory_warning="本次未能载入相关长期记忆。"
        project_info=""
        refs=[]
        if body.get("projectId"):
            from harness import projects
            project_info,refs=projects.context(STATE/actor,body["projectId"])
        response = run_turn(*args, api_key=key, session_id=session_id, actor=actor, memories=memories, inbox=body.get("inbox",[]), runtime_id=body.get("runtimeId",""), project_info=project_info)
        outcomes=response.pop("memoryToolResults",[])
        if refs:response["projectSources"]=refs
        if mid and not body.get("background"):
            try:personal.remember_turn(actor,session_id,mid,args[0],response["reply"],tools=outcomes,skip=bool({"update_memory","forget_memory"}.intersection(response["tools"])))
            except Exception as exc:
                logging.warning("Memory event: %s",type(exc).__name__)
                memory_warning+="本轮对话未写入自动记忆提取队列。"
        if memory_warning:response["memoryWarning"]=memory_warning
        self.send_json(200, response)


if __name__ == "__main__":
    if os.getenv("BEDROCK_MODEL"): bedrock.start()
    ThreadingHTTPServer((os.getenv("BIND_ADDRESS", "127.0.0.1"), 8080), Runtime).serve_forever()
