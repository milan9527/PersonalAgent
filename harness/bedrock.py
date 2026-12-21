"""Translate the Harness Messages protocol to Amazon Bedrock ConverseStream."""
import base64
import json
import logging
import os
import re
import threading
import uuid
from http.server import ThreadingHTTPServer

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from harness import telemetry, skill_routing
from shared.http_json import JsonHandler


def blocks(value):
    return [{"type": "text", "text": value}] if isinstance(value, str) else value


def content(block):
    kind = block["type"]
    if kind == "text":
        return {"text": block["text"]} if block.get("text", "").strip() else None
    if kind == "image":
        src = block["source"]
        return {"image": {"format": src["media_type"].split("/")[-1],
                          "source": {"bytes": base64.b64decode(src["data"], validate=True)}}}
    if kind == "tool_use":
        return {"toolUse": {"toolUseId": block["id"], "name": block["name"], "input": block["input"]}}
    if kind == "tool_result":
        values = [v for item in blocks(block.get("content", "")) if (v := content(item))]
        result = {"toolUseId": block["tool_use_id"], "content": values or [{"text": "(empty)"}]}
        if block.get("is_error"):
            result["status"] = "error"
        return {"toolResult": result}
    return None


def converse_request(body, model, scope=None):
    system = [b["text"] for b in blocks(body.get("system", "")) if b.get("text")]
    messages = []
    for msg in body["messages"]:
        parts = blocks(msg["content"])
        if msg["role"] == "system":
            system.extend(b["text"] for b in parts if b.get("text"))
            continue
        values = [v for b in parts if (v := content(b))]
        if not values:
            continue
        if messages and messages[-1]["role"] == msg["role"]:
            messages[-1]["content"].extend(values)
        else:
            messages.append({"role": msg["role"], "content": values})
    request = {"modelId": model, "messages": messages,
               "inferenceConfig": {"maxTokens": min(body["max_tokens"], 8192)}}
    if system:
        request["system"] = [{"text": "\n".join(system)}]
    if body.get("tools"):
        request["toolConfig"] = {"tools": [{"toolSpec": {"name": tool["name"], "description": tool["description"],
            "inputSchema": {"json": tool["input_schema"]}}} for tool in body["tools"]]}
        if scope is not None:
            scope.restrict(request["toolConfig"], messages, model)
    return request


def message_events(stream, model):
    indices = {}
    stop = None
    usage = {"input_tokens": 0, "output_tokens": 0}
    for event in stream:
        if "messageStart" in event:
            yield {"type":"message_start","message":{"id":"msg_"+uuid.uuid4().hex,"type":"message","role":"assistant",
                   "model":model,"content":[],"stop_reason":None,"stop_sequence":None,"usage":dict(usage)}}
        elif "contentBlockStart" in event:
            item = event["contentBlockStart"]
            if "toolUse" in item["start"]:
                tool = item["start"]["toolUse"]
                index = indices[item["contentBlockIndex"]] = len(indices)
                yield {"type":"content_block_start","index":index,"content_block":{"type":"tool_use",
                       "id":tool["toolUseId"],"name":tool["name"],"input":{}}}
        elif "contentBlockDelta" in event:
            item = event["contentBlockDelta"]
            delta = item["delta"]
            key = item["contentBlockIndex"]
            if "text" in delta:
                if key not in indices:
                    indices[key] = len(indices)
                    yield {"type":"content_block_start","index":indices[key],"content_block":{"type":"text","text":""}}
                payload = {"type":"text_delta","text":delta["text"]}
            elif "toolUse" in delta:
                payload = {"type":"input_json_delta","partial_json":delta["toolUse"]["input"]}
            else:
                continue
            yield {"type":"content_block_delta","index":indices[key],"delta":payload}
        elif "contentBlockStop" in event:
            key = event["contentBlockStop"]["contentBlockIndex"]
            if key in indices:
                yield {"type":"content_block_stop","index":indices[key]}
        elif "messageStop" in event:
            stop = event["messageStop"]["stopReason"]
        elif "metadata" in event:
            counts = event["metadata"].get("usage", {})
            usage = {"input_tokens":counts.get("inputTokens",0),"output_tokens":counts.get("outputTokens",0)}
        elif any(key.endswith("Exception") for key in event):
            raise RuntimeError(next(iter(event)))
    if stop not in ("end_turn","tool_use","max_tokens","stop_sequence"):
        raise RuntimeError("Incomplete or blocked Bedrock response")
    yield {"type":"message_delta","delta":{"stop_reason":stop,"stop_sequence":None},"usage":usage}
    yield {"type":"message_stop"}


class Messages(JsonHandler):
    def do_GET(self):
        return self.send_json(200, {"data": [{"id": os.environ["BEDROCK_MODEL"]}]})

    def do_POST(self):
        path = re.fullmatch(r"/skills/([a-f0-9]{32})/v1/messages", self.path)
        scope = skill_routing.lookup(path[1]) if path else None
        if self.path != "/v1/messages" and scope is None:
            return self.send_json(404, {})
        model = (scope.model if scope else None) or os.environ["BEDROCK_MODEL"]
        with telemetry.tracer.start_as_current_span("chat "+model, context=telemetry.model_parent,
                attributes={"gen_ai.operation.name":"chat","gen_ai.provider.name":"aws.bedrock",
                            "gen_ai.request.model":model},record_exception=False) as span:
            return self.stream_model(model, span, scope)

    def stream_model(self, model, span, scope):
        try:
            req = converse_request(self.read_json(), model, scope)
            client = boto3.client("bedrock-runtime", config=Config(read_timeout=180))
            try:
                stream = client.converse_stream(**req)["stream"]
            except ClientError as exc:
                error = exc.response["Error"]
                if error["Code"]!="ValidationException" or "toolChoice" not in req.get("toolConfig",{}) or "tool" not in error["Message"].lower():
                    raise
                del req["toolConfig"]["toolChoice"]
                stream = client.converse_stream(**req)["stream"]
        except Exception as exc:
            if scope and isinstance(exc,ClientError):
                code = exc.response["Error"]["Code"]
                scope.model_error = f"Bedrock 调用 {model} 失败（{code}）。请检查此模型的访问权限及工具支持，或在会话中更换模型。"
            telemetry.failed(span, type(exc).__name__)
            logging.warning("Bedrock request failed: %s", getattr(exc, "response", {}).get("Error", {}).get("Code",type(exc).__name__))
            return self.send_json(502, {"type":"error","error":{"type":"api_error","message":"Bedrock model call failed"}})
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.end_headers()
        def send(event):
            self.wfile.write(("event: "+event["type"]+"\ndata: "+json.dumps(event)+"\n\n").encode())
            self.wfile.flush()
        try:
            for event in message_events(stream,model):
                if event["type"] == "message_delta":
                    for key,value in event.get("usage",{}).items():
                        span.set_attribute("gen_ai.usage."+key,value)
                send(event)
        except (BrokenPipeError,ConnectionResetError):
            pass
        except Exception as exc:
            telemetry.failed(span, type(exc).__name__)
            logging.warning("Bedrock stream interrupted: %s",type(exc).__name__)
            send({"type":"error","error":{"type":"api_error","message":"Bedrock response interrupted"}})
        finally:
            stream.close()


def start():
    server = ThreadingHTTPServer(("127.0.0.1",0), Messages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ["DEEPSEEK_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
    return server
