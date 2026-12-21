"""Account-owned agent definitions and turn-local delegation inside one Runtime."""
import contextvars
import fcntl
import hmac
import json
import logging
import re
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

from harness import documents, registry, telemetry
from shared.http_json import JsonHandler

# Generated documents and external drafts go through the main agent's delivery flow.
READ_TOOLS = set(registry.CORE) | {
    "web_fetch", "read_document", "list_documents", "search_documents", "recall_memories",
    "list_agenda", "find_free_slots", "list_inbox", "read_skill",
    "a_stock_quote", "a_stock_kline", "aws_agentic", "list_capabilities",
} | {name for name in registry.ITEMS if name.startswith("aws___")}


def profiles(folder):
    return registry.config(folder, "agents.json")


def choices(values, allowed, limit):
    if not isinstance(values, list) or len(values) > limit or any(
        not isinstance(value, str) or value not in allowed for value in values
    ):
        raise ValueError("选项无效或权限已变更，请刷新后重试。")
    return list(dict.fromkeys(values))


def clean_text(data, key, limit, required=True):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > limit or required and not value.strip():
        raise ValueError("请输入有效的文本，最多 %d 字。" % limit)
    return value.strip()


def generate(folder, body, compose):
    key = str(uuid.UUID(body["id"]))
    items = profiles(folder)
    if key in items:
        return {"saved":key}
    if len(items) >= 32:
        raise ValueError("每个账号最多保存 32 个子 Agent。")
    text = clean_text(body, "text", 4000, False)
    source = {}
    if body.get("fileId"):
        doc = documents.read(folder / "documents", str(uuid.UUID(body["fileId"])))
        if not doc.get("content", "").strip():
            raise ValueError(doc.get("note") or "文档没有可读取的正文，请选择文字版文档。")
        source = {"title":doc["title"], "content":doc["content"]}
    if not text and not source:
        raise ValueError("请描述子 Agent 的工作，或选择一份文档。")
    grants = body.get("definition", {})
    if not isinstance(grants, dict):
        raise ValueError("工具和技能选项无效。")
    config = {k:grants[k] for k in ("tools","skills","fileIds","allowAttachment") if k in grants}
    role = compose(json.dumps({"description":text,"document":source},ensure_ascii=False))
    config.update(name=clean_text(role,"name",48), instructions=clean_text(role,"instructions",4000), mode="auto")
    return manage(folder, "agents.generate", {"id":key,"expected":0,"definition":config})


def manage(folder, action, body):
    if action == "agents.mentions":
        return {"items":[{"id":item["id"], "name":item["name"], "description":item["instructions"][:100]}
                         for item in profiles(folder).values() if item["mode"] != "off"]}
    enabled = registry.snapshot(folder, for_subagent=True)
    mcp_tools = {k:v["label"] for k,v in enabled["tools"].items() if "mcp" in v}
    tools = sorted(READ_TOOLS.intersection(enabled["tools"]) | mcp_tools.keys())
    skills = sorted(enabled["skills"])
    if action == "agents.list":
        return {"items": list(profiles(folder).values()), "tools": tools, "mcpTools":mcp_tools, "skills": skills,
                "files": documents.listing(folder / "documents")}
    folder.mkdir(mode=0o700, exist_ok=True, parents=True)
    with (folder / ".agents.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        items = profiles(folder)
        key = str(uuid.UUID(body["id"]))
        previous = items.get(key)
        generating = action == "agents.generate"
        if generating and previous:
            return {"saved":key}
        if body.get("expected") != (previous["version"] if previous else 0):
            raise ValueError("配置已变更，请刷新后重试。")
        if action == "agents.delete" and previous:
            del items[key]
        elif action == "agents.save" or generating:
            config = body.get("definition")
            if not isinstance(config, dict):
                raise ValueError("子 Agent 配置格式无效。")
            name = clean_text(config, "name", 48)
            if "@" in name or any(c in name for c in "\r\n\t"):
                raise ValueError("名称不能含 @ 或换行。")
            names = {item["name"].casefold() for id_, item in items.items() if id_ != key}
            base = name
            suffix = 2
            while name.casefold() in names:
                if not generating:
                    raise ValueError("请使用不同的子 Agent 名称。")
                ending = f" {suffix}"
                name = base[:48-len(ending)] + ending
                suffix += 1
            mode = config.get("mode", "auto")
            if mode not in ("mention", "auto", "off"):
                raise ValueError("请选择调用方式。")
            if not previous and len(items) >= 32:
                raise ValueError("每个账号最多保存 32 个子 Agent。")
            selected = choices(config.get("tools", []), tools, len(tools))
            files = config.get("fileIds", [])
            if not isinstance(files,list) or len(files)>8 or any(not isinstance(f,str) for f in files):
                raise ValueError("最多选择八个文件。")
            ids = [str(uuid.UUID(f)) for f in files]
            attachment = config.get("allowAttachment", False)
            if not isinstance(attachment, bool) or attachment and "read_document" not in selected:
                raise ValueError("允许读取本轮附件须启用阅读文件工具。")
            if ids and ("read_document" not in selected or any(
                not documents.metadata_path(folder / "documents", f).is_file() for f in ids
            )):
                raise ValueError("请选择阅读文件工具以及当前账号已有的文件。")
            items[key] = {"id": key, "version": (previous["version"] if previous else 0) + 1,
                          "name": name, "instructions": clean_text(config, "instructions", 4800),
                          "mode": mode, "tools": selected,
                          "skills": choices(config.get("skills", []), skills, len(skills)),
                          "fileIds": list(dict.fromkeys(ids)), "allowAttachment": attachment}
            # Older clients can still update their explicitly configured behavior.
            for field, limit in (("when",480),("output",600)):
                if config.get(field):
                    items[key][field] = clean_text(config, field, limit)
        else:
            raise ValueError("子 Agent 不存在。")
        documents.write_json(folder / "agents.json", items)
    return {"deleted": key} if action == "agents.delete" else {"saved": key}


def access(profile, enabled):
    skills = {k: v for k, v in enabled["skills"].items() if k in profile["skills"]}
    if "a-stock-data" in skills:
        # The role can use the skill's methods without separately publishing its
        # leaf tools. An account-level revocation still takes effect on every turn.
        adapters = {k: enabled["tools"][k] for k in ("a_stock_quote", "a_stock_kline") if k in enabled["tools"]}
        skills["a-stock-data"] = {**skills["a-stock-data"], "adapters": adapters}
    return {"tools": {k: v for k, v in enabled["tools"].items() if (k in READ_TOOLS or "mcp" in v) and k in profile["tools"]},
            "skills": skills}


def prepare_documents(folder, destination, item, tools, attachment_id):
    destination.mkdir()
    if "read_document" not in tools:
        return []
    ids = list(item["fileIds"])
    if attachment_id and item.get("allowAttachment"):
        ids.append(str(uuid.UUID(attachment_id)))
    refs = []
    for key in dict.fromkeys(ids):
        try:
            doc = documents.read(folder, key)
        except FileNotFoundError:
            refs.append({"id":key, "status":"unavailable"})
            continue
        documents.write_json(documents.metadata_path(destination, key), doc)
        refs.append({"id":key, "title":doc["title"]})
    return refs


def selected_profiles(items, message):
    # Do not interpret a file's title or the application's attachment instructions as a mention.
    question = message.split("\n\n附件（我的文件）：", 1)[0]
    mentioned = {}
    # Generated names may share a prefix, e.g. "采购" and "采购 2".
    enabled = sorted((item for item in items.values() if item["mode"] != "off"),
                     key=lambda item:len(item["name"]), reverse=True)
    if enabled:
        names = "|".join("(" + re.escape(item["name"]) + ")" for item in enabled)
        for match in re.finditer(r"[@＠](?:" + names + r")(?=$|[\s,:;!?，。：；、！？])", question, re.I):
            item = enabled[match.lastindex - 1]
            mentioned[item["id"]] = item
    return mentioned, {k:v for k,v in items.items() if v["mode"] == "auto" and k not in mentioned}


class Team:
    """The parent can request only predeclared workers; child prompts never accept model-written arguments."""

    def __init__(self, mentioned, automatic, run, progress, deadline):
        self.mentioned, self.automatic = mentioned, automatic
        self.run, self.progress, self.deadline = run, progress, deadline
        self.lock = threading.Lock()
        self.rows, self.futures = {}, {}
        self.token = secrets.token_urlsafe(32)
        self.endpoint = ""

    def report(self, item, status, **detail):
        with self.lock:
            row = self.rows.setdefault(item["id"], {"id":item["id"], "name":item["name"]})
            row.update(status=status, **detail)
            if self.progress:
                self.progress("delegating", agents=[{k:v for k,v in r.items() if k in ("name","status","tool","step")}
                                                    for r in self.rows.values()])

    def execute(self, item):
        try:
            self.report(item, "running")
            if time.monotonic() >= self.deadline:
                raise TimeoutError()
            def observe(stage, **data):
                self.report(item, "running", **{k:v for k,v in data.items() if k in ("step","tool")})
            with telemetry.tracer.start_as_current_span("invoke_agent personal-subagent",
                    attributes={"gen_ai.operation.name":"invoke_agent", "personal.agent.id":item["id"]},
                    record_exception=False) as span:
                try:
                    result = self.run(item, observe)
                except Exception as exc:
                    telemetry.failed(span, type(exc).__name__)
                    raise
            self.report(item, "done", reply=result["reply"][:12000], sources=result["sources"],
                        documentSources=result.get("documentSources", []), tools=result["tools"], usedSkills=result.get("usedSkills", []),
                        **({"toolLabels":result["toolLabels"]} if result.get("toolLabels") else {}))
        except Exception as exc:
            logging.warning("Delegation failed: %s", type(exc).__name__)
            message = "子任务超时。" if isinstance(exc, TimeoutError) else f"子任务未完成（{type(exc).__name__}）。"
            self.report(item, "failed", error=message)
        with self.lock:
            return dict(self.rows[item["id"]])

    def collect(self, ids, available):
        if not isinstance(ids, list) or not ids or len(ids) > len(available) or any(
            not isinstance(i, str) or i not in available for i in ids
        ):
            raise ValueError("只能调用本轮允许的子 Agent。")
        with self.lock:
            for i in ids:
                if i not in self.futures:
                    self.futures[i] = self.pool.submit(contextvars.copy_context().run, self.execute, available[i])
            tasks = [self.futures[i] for i in dict.fromkeys(ids)]
        return [task.result() for task in tasks]

    @contextmanager
    def opened(self):
        team = self
        class Delegate(JsonHandler):
            def log_request(self, *args): pass

            def do_POST(self):
                if self.path != "/delegate" or not hmac.compare_digest(self.headers.get("Authorization",""), team.token):
                    return self.send_json(403, {})
                try:
                    results = team.collect(self.read_json().get("ids"), team.automatic)
                    self.send_json(200, {"agents":results})
                except ValueError as exc:
                    self.send_json(400, {"error":str(exc)})
        with ThreadPoolExecutor(max_workers=3) as self.pool:
            if not self.automatic:
                yield self
                return
            with ThreadingHTTPServer(("127.0.0.1", 0), Delegate) as server:
                self.endpoint = f"http://127.0.0.1:{server.server_port}/delegate"
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try: yield self
                finally:
                    server.shutdown()
                    thread.join()
