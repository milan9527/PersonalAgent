"""User-owned Streamable HTTP MCP connections and explicit tool grants."""
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import socket
import time
import uuid
from urllib.parse import urlsplit

import boto3
import urllib3
from botocore.config import Config
from botocore.exceptions import ClientError

from harness.documents import write_json

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26")
MAX_CONNECTIONS = 12
MAX_TOOLS = 60
MAX_REPLY = 512_000


def endpoint(value):
    if not isinstance(value, str) or len(value) > 2048 or re.search(r"[\s\x00-\x1f\x7f]", value):
        raise ValueError("请输入公开的 HTTPS MCP 地址。")
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.port not in (None, 443)
            or url.username is not None or url.password is not None or "#" in value):
        raise ValueError("MCP 地址须为公开 HTTPS，端口使用 443，凭据请填在令牌字段。")
    return url


def response_message(response, request_id, deadline):
    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if content_type == "application/json":
        raw = response.read(MAX_REPLY + 1)
        if len(raw) <= MAX_REPLY:
            return json.loads(raw)
    elif content_type == "text/event-stream":
        remaining = MAX_REPLY
        data = []
        while remaining and time.monotonic() < deadline:
            line = response.readline(remaining)
            if not line:
                break
            remaining -= len(line)
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" ").rstrip(b"\r\n"))
            elif not line.strip() and data:
                message = json.loads(b"\n".join(data))
                if isinstance(message, dict) and message.get("id") == request_id:
                    return message
                data.clear()
    raise ValueError("MCP 服务未返回有效的 JSON-RPC 响应，或响应超出限制。")


class RemoteMcp:
    def __init__(self, url, token=""):
        self.target = endpoint(url)
        self.token = token
        self.session = ""
        self.version = PROTOCOLS[1]
        self.deadline = time.monotonic() + 18
        self.pool = None
        self.host = self.target.hostname.encode("idna").decode()
        self.path = self.target._replace(scheme="", netloc="", path=self.target.path or "/").geturl()

    def __enter__(self):
        try:
            try:
                records = socket.getaddrinfo(self.host,443,type=socket.SOCK_STREAM)
            except OSError:
                raise ValueError("无法解析 MCP 服务域名。") from None
            addresses = [ipaddress.ip_address(row[4][0]) for row in records]
            if not addresses or not all(ip.is_global and not ip.is_multicast and not ip.is_reserved for ip in addresses):
                raise ValueError("MCP 服务须使用公开网络地址。")
            self.pool = urllib3.HTTPSConnectionPool(str(min(addresses,key=lambda ip:ip.version)),port=443,
                                                   server_hostname=self.host,assert_hostname=self.host)
            info = self.rpc("initialize", {"protocolVersion":self.version,"capabilities":{},
                                           "clientInfo":{"name":"PersonalAgent","version":"1"}})
            capabilities = info.get("capabilities")
            if info.get("protocolVersion") not in PROTOCOLS or not isinstance(capabilities,dict) or "tools" not in capabilities:
                raise ValueError("服务未提供受支持的 MCP 工具协议。")
            self.version = info["protocolVersion"]
            self.rpc("notifications/initialized", {}, notification=True)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.pool:
            try:
                if self.session and time.monotonic() < self.deadline:
                    response = self.request("DELETE", None, limit=1)
                    response.close()
                    response.release_conn()
            except ValueError:
                pass
            finally:
                self.pool.close()

    def request(self, verb, payload, limit=7):
        remaining = min(limit, self.deadline-time.monotonic())
        if remaining <= 0:
            raise ValueError("MCP 服务响应超时。")
        headers = {"Host":self.host,"Content-Type":"application/json","Accept":"application/json, text/event-stream",
                   "Accept-Encoding":"identity","MCP-Protocol-Version":self.version}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        try:
            return self.pool.urlopen(verb,self.path,body=payload,headers=headers,redirect=False,retries=False,
                                     preload_content=False,timeout=urllib3.Timeout(total=remaining,connect=min(4,remaining)))
        except (OSError, urllib3.exceptions.HTTPError):
            raise ValueError("无法连接 MCP 服务，请检查 HTTPS 地址和服务状态。") from None

    def rpc(self, method, params, notification=False):
        message = {"jsonrpc":"2.0","method":method,"params":params}
        if not notification:
            message["id"] = uuid.uuid4().hex
        response = self.request("POST",json.dumps(message).encode())
        try:
            if not 200 <= response.status < 300:
                raise ValueError(f"MCP 服务返回 HTTP {response.status}，请检查地址或访问令牌。")
            if notification:
                return {}
            if method == "initialize":
                session = response.headers.get("Mcp-Session-Id", "")
                if session and not re.fullmatch(r"[!-~]{1,256}", session):
                    raise ValueError("MCP 服务返回的会话编号无效。")
                self.session = session
            raw = response_message(response,message["id"],self.deadline)
            if (not isinstance(raw, dict) or raw.get("jsonrpc") != "2.0" or raw.get("id") != message["id"]
                    or not isinstance(raw.get("result"), dict)):
                raise ValueError("MCP 服务未能完成此操作。")
            return raw["result"]
        except (UnicodeError, json.JSONDecodeError, OSError, urllib3.exceptions.HTTPError):
            raise ValueError("MCP 服务响应超时或格式无效。") from None
        finally:
            response.close()
            response.release_conn()


def tool_id(connection, name):
    return "mcp_" + connection.replace("-","")[:12] + "_" + hashlib.sha256(name.encode()).hexdigest()[:12]


def redact(value, token):
    if isinstance(value,str) and token:
        return value.replace(token,"[REDACTED]")
    if isinstance(value,dict) and token:
        return {redact(k,token):redact(v,token) for k,v in value.items()}
    if isinstance(value,list) and token:
        return [redact(item,token) for item in value]
    return value


def discover(url, token):
    tools, cursor, seen = {}, None, set()
    with RemoteMcp(url, token) as client:
        for _ in range(8):
            page = client.rpc("tools/list", {"cursor":cursor} if cursor else {})
            if not isinstance(page.get("tools"), list):
                raise ValueError("MCP 服务未返回工具列表。")
            for spec in page["tools"]:
                if not isinstance(spec, dict):
                    continue
                name, schema = spec.get("name"), spec.get("inputSchema")
                if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name)
                        or not isinstance(schema, dict) or schema.get("type") != "object"):
                    continue
                if len(json.dumps(schema)) > 12000 or name in tools or token and token in name:
                    continue
                description = spec.get("description")
                tools[name] = {"name":name,"description":redact(description[:1200], token) if isinstance(description,str) else "",
                               "schema":redact(schema,token)}
                if len(tools) > MAX_TOOLS:
                    raise ValueError(f"该服务工具超过 {MAX_TOOLS} 个，请缩小服务提供的工具范围。")
            cursor = page.get("nextCursor")
            if not cursor:
                return tools
            if not isinstance(cursor,str) or len(cursor) > 2048 or cursor in seen:
                break
            seen.add(cursor)
    raise ValueError("MCP 工具列表分页超出限制或格式无效。")


def settings(folder):
    from harness.registry import config
    return config(folder, "mcp.json")


def secret_path(folder, connection):
    prefix = os.environ.get("MCP_SECRET_PREFIX")
    if not prefix:
        raise ValueError("本部署未配置 MCP 凭据存储。")
    return f"{prefix}/{uuid.UUID(folder.name)}/{uuid.UUID(connection)}"


def secret_store():
    return boto3.client("secretsmanager",config=Config(connect_timeout=2,read_timeout=4,retries={"total_max_attempts":1}))


def token_for(folder, row):
    if not row.get("authenticated"):
        return ""
    try:
        return secret_store().get_secret_value(SecretId=secret_path(folder,row["id"]))["SecretString"]
    except ClientError:
        raise ValueError("无法读取 MCP 凭据，请重新连接服务。") from None


def remove_token(folder, connection):
    try:
        secret_store().delete_secret(SecretId=secret_path(folder,connection),ForceDeleteWithoutRecovery=True)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise


def public_rows(rows):
    return {"items":[{k:v for k,v in row.items() if k!="tools"} |
                     {"tools":[{"id":tool_id(row["id"],name),"name":name,"description":spec["description"],
                                "enabled":name in row["allowed"]} for name,spec in row["tools"].items()]}
                     for row in rows.values()]}


def manage(folder, action, body):
    if action == "mcp.list":
        return public_rows(settings(folder))
    connection = str(uuid.UUID(body["id"]))
    settings(folder)
    with (folder/".mcp.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        rows = settings(folder)
        row = rows.get(connection)
        if action == "mcp.add":
            if row:
                return public_rows(rows)
            name, url, token = body.get("name",""), body.get("url",""), body.get("token","")
            if not isinstance(name,str) or not 1 <= len(name.strip()) <= 60:
                raise ValueError("请输入 1 至 60 字的连接名称。")
            endpoint(url)
            if not isinstance(token,str) or token and not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,8192}",token):
                raise ValueError("请输入有效的 Bearer Token。")
            if len(token) >= 8 and token in url:
                raise ValueError("请将令牌仅填在令牌字段。")
            if len(rows) >= MAX_CONNECTIONS or any(item["name"].casefold()==name.strip().casefold() for item in rows.values()):
                raise ValueError("连接名称已使用，或已达到连接数量上限。")
            tools = discover(url, token)
            if token:
                secret_store().create_secret(Name=secret_path(folder,connection),SecretString=token)
            rows[connection] = {"id":connection,"name":name.strip(),"url":url,"authenticated":bool(token),
                                "enabled":True,"tools":tools,"allowed":[],"revision":1}
        elif not row:
            if action == "mcp.remove":
                return public_rows(rows)
            raise ValueError("该 MCP 连接已移除。")
        elif body.get("revision") != row["revision"]:
            raise ValueError("此连接已更新，请刷新后再编辑。")
        elif action == "mcp.refresh":
            tools = discover(row["url"], token_for(folder,row))
            row["allowed"] = [k for k in row["allowed"] if k in tools and row["tools"][k] == tools[k]]
            row.update(tools=tools,revision=row["revision"]+1)
        elif action == "mcp.configure":
            allowed, enabled = body.get("tools"), body.get("enabled")
            if (type(enabled) is not bool or not isinstance(allowed,list) or len(allowed)>MAX_TOOLS
                    or any(not isinstance(k,str) or k not in row["tools"] for k in allowed)):
                raise ValueError("工具选择已失效，请刷新连接。")
            row.update(allowed=list(dict.fromkeys(allowed)),enabled=enabled,revision=row["revision"]+1)
        elif action == "mcp.remove":
            if row["authenticated"]:
                remove_token(folder,connection)
            del rows[connection]
        else:
            raise ValueError("未知 MCP 操作。")
        try:
            write_json(folder/"mcp.json",rows)
        except OSError:
            if action == "mcp.add" and token:
                remove_token(folder,connection)
            raise
        return public_rows(rows)


def snapshot(folder):
    return {tool_id(row["id"],name):{"label":f'{row["name"]} · {name}',
                                     "description":f'MCP {row["name"]} · {name}。'+row["tools"][name]["description"],
                                     "mcp":{"connection":row["id"],"name":name,"schema":row["tools"][name]["schema"],
                                            "revision":row["revision"]}}
            for row in settings(folder).values() if row["enabled"] for name in row["allowed"]}


def call(folder, descriptor, arguments):
    row = settings(folder).get(descriptor["connection"])
    name = descriptor["name"]
    if not row or not row["enabled"] or name not in row["allowed"] or row["revision"] != descriptor["revision"]:
        raise ValueError("该 MCP 工具权限已变更，请发起新一轮对话。")
    token = token_for(folder,row)
    with RemoteMcp(row["url"],token) as client:
        data = client.rpc("tools/call", {"name":name,"arguments":arguments})
    content = data.get("content")
    text = [part["text"] for part in (content if isinstance(content,list) else []) if isinstance(part,dict)
            and part.get("type")=="text" and isinstance(part.get("text"),str)]
    if "structuredContent" in data:
        text.append(json.dumps(data["structuredContent"],ensure_ascii=False))
    output = redact("\n".join(text),token)
    return {"status":"error" if data.get("isError") else "ok" if text else "unavailable",
            "output":output[:12000],"truncated":len(output)>12000}
