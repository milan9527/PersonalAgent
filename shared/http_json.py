import json
import uuid
from http.server import BaseHTTPRequestHandler


def runtime_session_id(conversation_id, release):
    # The AgentCore VM is pinned to a release. The EFS conversation ID stays stable.
    return str(uuid.uuid5(uuid.UUID(conversation_id), "agentcore-runtime/" + release))


class JsonHandler(BaseHTTPRequestHandler):
    def send_json(self, status, value, headers=None):
        data = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, item in (headers or {}).items(): self.send_header(key, item)
        self.end_headers()
        self.wfile.write(data)

    def read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if self.headers.get_content_type() != "application/json" or not 0 < length <= 2_000_000:
            raise ValueError("需要 JSON 请求，最大 2 MB。")
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError("需要 JSON 对象。")
        return body
