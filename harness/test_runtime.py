"""Exercise the official dsh process with a scripted, local Messages endpoint."""
import json
from io import BytesIO
import os
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen
from deepseek_harness.errors import HarnessError

from backend.api import Api, invoke, read_runtime
from harness import agent
from harness.runtime import Runtime


class Messages(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"object":"list","data":[{"id":"deepseek-v4-flash"}]}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        blocks = [b for m in body["messages"] for b in m["content"]]
        results = [b for b in blocks if b["type"] == "tool_result"]
        if len(results) == 0:
            name, args = "find_free_slots", {"date": "2027-01-08", "start": "09:00", "end": "11:00", "minutes": 30}
        elif len(results) == 1:
            slots = json.loads(results[-1]["content"][0]["text"])["slots"]
            name, args = "propose_event", {"title": "晨间复盘", **slots[0]}
        else:
            name, args = None, {}
        msg = {"type": "tool_use", "id": uuid.uuid4().hex, "name": name, "input": {}} if name else {"type": "text", "text": ""}
        events = [{"type": "message_start", "message": {"usage": {"input_tokens": 8, "output_tokens": 0}}},
                  {"type": "content_block_start", "index": 0, "content_block": msg}]
        if name:
            events.append({"type": "content_block_delta", "index": 0,
                           "delta": {"type": "input_json_delta", "partial_json": json.dumps(args)}})
        else:
            for part in ("请核对", "草稿。"):
                events.append({"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":part}})
        events.extend([{"type": "content_block_stop", "index": 0},
                       {"type": "message_delta", "delta": {"stop_reason": "tool_use" if name else "end_turn"},
                        "usage": {"output_tokens": 20}}, {"type": "message_stop"}])
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode())
            self.wfile.flush()
            if event.get("delta", {}).get("text") == "请核对":
                time.sleep(0.40)


class Integration(unittest.TestCase):
    def serve(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, "http://127.0.0.1:" + str(server.server_port)

    def test_failed_harness_turn_returns_a_job_error_without_transport_replay(self):
        _, url = self.serve(Runtime)
        request = Request(url + "/invocations", json.dumps({"prompt":"生成草稿"}).encode(),
                          {"Content-Type":"application/json","X-Amzn-Bedrock-AgentCore-Runtime-Session-Id":str(uuid.uuid4())})
        with patch.object(Runtime, "execute", side_effect=HarnessError("failed after tool call")) as execute:
            with urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("error", json.load(response))
            execute.assert_called_once()

    def test_two_service_turn_and_resume(self):
        model, url = self.serve(Messages)
        model.requests = []
        _, rt = self.serve(Runtime)
        _, api = self.serve(Api)
        agenda = [{"title": "晨会", "date": "2027-01-08", "time": "09:00", "endTime": "09:45", "endDate": ""}]
        def send(prompt, session=None):
            data = json.dumps({"prompt": prompt, "timeZone": "Asia/Shanghai", "sessionId": session, "agenda": agenda}).encode()
            req = Request(api + "/api/assistant", data, {"Content-Type": "application/json", "X-Assistant-Token": "test"})
            with urlopen(req, timeout=45) as response:
                return json.load(response)
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "STATE", Path(directory)), patch.dict(
                os.environ, {"DEEPSEEK_API_KEY": "local-fixture", "DEEPSEEK_BASE_URL": url,
                "LOCAL_RUNTIME_URL": rt, "APP_ACCESS_TOKEN": "test", "DEEPSEEK_CREDENTIAL_PROVIDER": ""}):
            first = send("在早上九至十一点之间找半小时复盘")
            self.assertNotIn("error", first, first)
            self.assertEqual(first["tools"], ["find_free_slots", "propose_event"])
            self.assertEqual(first["drafts"][0]["time"], "09:45")
            self.assertEqual(first["drafts"][0]["endTime"], "10:15")
            self.assertEqual({t["name"] for t in model.requests[0]["tools"]}, {"propose_event", "list_agenda", "find_free_slots"})
            second = send("上一条是什么？", first["sessionId"])
            self.assertEqual(second["sessionId"], first["sessionId"])
            self.assertEqual(second["drafts"], [])
            self.assertIn("早上九", json.dumps(model.requests[-1]["messages"], ensure_ascii=False))
            # RDS has no successful turn to mark a retry if the first response
            # failed after the Harness created its EFS session.
            retry = agent.run_turn("继续原会话", "UTC", None, [], api_key="local-fixture", session_id=first["sessionId"])
            self.assertEqual(retry["sessionId"], first["sessionId"])
            self.assertIn("早上九", json.dumps(model.requests[-1]["messages"], ensure_ascii=False))

    def test_chat_stream_reports_real_steps_and_tools_before_final_result(self):
        model, url = self.serve(Messages)
        model.requests = []
        _, rt = self.serve(Runtime)
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "STATE", Path(directory)), patch.dict(
                os.environ, {"DEEPSEEK_API_KEY":"local", "DEEPSEEK_BASE_URL":url, "LOCAL_RUNTIME_URL":rt}):
            events = []
            result = invoke({"prompt":"在上午安排半小时复盘"},str(uuid.uuid4()),events.append)
            self.assertEqual([e["tool"] for e in events if e.get("stage")=="tool"],result["tools"])
            self.assertEqual(result["tools"],["find_free_slots","propose_event"])
            self.assertEqual(events[-1],{"stage":"saving"})
            self.assertEqual([e["step"] for e in events if e.get("stage")=="analysis"],[1,2,3])
            self.assertEqual([e["preview"] for e in events if e.get("stage")=="answering"],
                             ["请核对","请核对草稿。"])
            self.assertEqual(result["reply"], "请核对草稿。")
        with self.assertRaises(ConnectionError):
            read_runtime(BytesIO(b'data: {"heartbeat":true}\n\n'),"text/event-stream",lambda _: None)
