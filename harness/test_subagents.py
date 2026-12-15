import json
import os
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from harness import agent, documents, subagents


class ScriptedModel(BaseHTTPRequestHandler):
    def log_request(self, *args): pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system = json.dumps(body.get("system", ""), ensure_ascii=False)
        messages = body["messages"]
        tools = {t["name"]:t for t in body.get("tools", [])}
        with self.server.lock:
            self.server.observed.append((system, messages, set(tools)))
        last = messages[-1]["content"]
        reply, call = "PARENT_FINISHED", None
        if "CHILD_CHECK" in system:
            used = {part["name"] for m in messages if isinstance(m["content"], list)
                    for part in m["content"] if part.get("type") == "tool_use"}
            if "read_document" in used:
                reply = "CHILD_VERIFIED"
            elif "list_documents" in used:
                role = next(name for name in self.server.documents if "CHILD_CHECK " + name in system)
                call = ("read_document", {"id":self.server.documents[role]})
            else:
                call = ("list_documents", {})
        elif "delegate_agents" in tools and not any(isinstance(v, dict) and v.get("type") == "tool_result" for v in last):
            ids = tools["delegate_agents"]["input_schema"]["properties"]["ids"]["items"]["enum"]
            call = ("delegate_agents", {"ids": ids})
        msg = {"type":"text","text":reply}
        if call:
            msg = {"type":"tool_use","id":uuid.uuid4().hex,"name":call[0],"input":{}}
        events = [{"type":"message_start","message":{"usage":{"input_tokens":5,"output_tokens":0}}},
                  {"type":"content_block_start","index":0,"content_block":msg}]
        if call:
            events.append({"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":json.dumps(call[1])}})
        events.extend([{"type":"content_block_stop","index":0},{"type":"message_delta",
                       "delta":{"stop_reason":"tool_use" if call else "end_turn"},"usage":{"input_tokens":5,"output_tokens":8}},
                       {"type":"message_stop"}])
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.end_headers()
        for e in events:
            self.wfile.write(("event: "+e["type"]+"\ndata: "+json.dumps(e)+"\n\n").encode())


def save(folder, name, mode, file_id=None):
    key = str(uuid.uuid4())
    definition = {"name":name,"mode":mode,"instructions":"CHILD_CHECK "+name,
                  "when":"需要查阅资料","output":"一句话",
                  "tools":["list_documents","read_document"],"fileIds":[file_id] if file_id else []}
    subagents.manage(folder,"agents.save",{"id":key,"expected":0,"definition":definition})
    return key


class SubagentTest(unittest.TestCase):
    def test_picker_and_routing_use_account_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            first, other = Path(directory)/"first", Path(directory)/"other"
            short = save(first,"采购","auto")
            long = save(first,"采购 2","mention")
            save(first,"停用角色","off")
            save(other,"私有角色","auto")
            items = subagents.manage(first,"agents.mentions",{})["items"]
            self.assertEqual({a["id"] for a in items}, {short,long})
            roles = subagents.profiles(first)
            mentioned, automatic = subagents.selected_profiles(roles,"请＠采购 2，检查条款。")
            self.assertEqual(set(mentioned),{long})
            self.assertEqual(set(automatic),{short})
            mentioned, automatic = subagents.selected_profiles(roles,"核对采购订单。")
            self.assertFalse(mentioned)
            self.assertEqual(set(automatic),{short})

    def test_sentence_generation_and_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            model = Mock(return_value={"name":"采购核查", "instructions":"核对合同中的付款日期。",
                                       "tools":["search_web"], "mode":"off"})
            body = {"id":str(uuid.uuid4()), "text":"帮我核对付款日期"}
            receipt = subagents.generate(folder, body, model)
            self.assertEqual(subagents.generate(folder, body, model), receipt)
            self.assertEqual(json.loads(model.call_args.args[0])["description"], body["text"])
            model.assert_called_once()
            profile = subagents.profiles(folder)[body["id"]]
            self.assertEqual((profile["mode"],profile["tools"],profile["skills"]), ("auto",[],[]))
            self.assertNotIn("when",profile)
            self.assertNotIn("output",profile)
            self.assertIn(body["id"],subagents.selected_profiles({body["id"]:profile}, "请核对日期")[1])
            new_id = str(uuid.uuid4())
            subagents.generate(folder, {**body,"id":new_id,"definition":{"tools":["search_web"]}}, model)
            other = subagents.profiles(folder)[new_id]
            self.assertEqual((other["name"],other["tools"]), ("采购核查 2",["search_web"]))

    def test_definition_from_an_owned_document(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = root / "owner" / "documents"
            files.mkdir(parents=True)
            doc = documents.upload(files, {"title":"作业手册.md","content":"每周复核到期的合同。"})
            model = Mock(return_value={"name":"复核员","instructions":"每周核对合同期限。"})
            body = {"id":str(uuid.uuid4()),"fileId":doc["id"]}
            with self.assertRaises(FileNotFoundError):
                subagents.generate(root/"other",body,model)
            with self.assertRaises(ValueError):
                subagents.generate(root/"owner",{"id":body["id"],"text":"  "},model)
            model.assert_not_called()
            subagents.generate(root/"owner",body,model)
            content = json.loads(model.call_args.args[0])["document"]
            self.assertEqual(content, {"title":"作业手册.md","content":"每周复核到期的合同。"})
            self.assertEqual(subagents.profiles(root/"owner")[body["id"]]["fileIds"], [])
            empty = str(uuid.uuid4())
            documents.write_json(documents.metadata_path(files,empty), {"title":"扫描件.pdf","content":"","note":"需要 OCR"})
            with self.assertRaisesRegex(ValueError,"OCR"):
                subagents.generate(root/"owner",{"id":str(uuid.uuid4()),"fileId":empty},model)
            model.assert_called_once()

    def test_roles_and_grants(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = save(root / "a","核查员","mention")
            self.assertFalse(subagents.profiles(root/"b"))
            item = subagents.profiles(root/"a")[key]
            self.assertEqual(subagents.selected_profiles({key:item},"请 @核查员 核对")[0],{key:item})
            self.assertEqual(subagents.selected_profiles({key:item},"读附件\n\n附件（我的文件）：@核查员 文件"),({},{}))
            with self.assertRaises(ValueError):
                subagents.manage(root/"b","agents.save",{"id":key,"expected":0,
                    "definition":{**item,"fileIds":[str(uuid.uuid4())]}})
            with self.assertRaises(ValueError):
                subagents.manage(root/"a","agents.delete",{"id":key,"expected":item["version"]+1})
            self.assertNotIn("read_document",subagents.access(item,{"skills":{},"tools":{}})["tools"])
            subagents.manage(root/"a","agents.delete",{"id":key,"expected":item["version"]})
            self.assertFalse(subagents.profiles(root/"a"))

    def test_attachment_grant_and_account_tool_revocation(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            files = base / "files"
            files.mkdir()
            attachment = str(uuid.uuid4())
            documents.write_json(documents.metadata_path(files, attachment), {"title":"attached.txt", "content":"selected"})
            item = {"fileIds":[], "allowAttachment":False, "tools":["read_document"], "skills":["aws-context"]}
            scope = {"read_document":{}}
            self.assertFalse(subagents.prepare_documents(files, base/"no-grant", item, scope, attachment))
            item["allowAttachment"] = True
            refs = subagents.prepare_documents(files, base/"granted", item, scope, attachment)
            self.assertEqual([r["id"] for r in refs], [attachment])
            self.assertFalse(subagents.prepare_documents(files, base/"revoked", item, {}, attachment))
            current = {"tools":{"search_web":{}}, "skills":{"a-stock-data":{}}}
            self.assertEqual(subagents.access(item,current),{"tools":{}, "skills":{}})

    def test_partial_failure_deduplication_and_manual_only(self):
        import time
        ran = []
        def execute(item, progress):
            ran.append(item["id"])
            if item["id"] == "broken": raise TimeoutError()
            return {"reply":"ok","sources":[],"tools":[]}
        automatic = {k:{"id":k,"name":k} for k in ("good","broken")}
        team = subagents.Team({},automatic,execute,None,time.monotonic()+10)
        with team.opened():
            result = team.collect(["good","broken"],automatic)
            self.assertEqual([r["status"] for r in result],["done","failed"])
            self.assertEqual(team.collect(["good"],automatic)[0]["reply"], "ok")
            with self.assertRaises(ValueError):team.collect(["manual"],automatic)
        self.assertCountEqual(ran, ["good","broken"])

    def test_parallel_mentions_and_automatic_tool_in_same_runtime(self):
        server = ThreadingHTTPServer(("127.0.0.1",0),ScriptedModel)
        server.observed,server.lock = [],threading.Lock()
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as directory, patch.object(agent,"STATE",Path(directory)), patch.dict(
            os.environ,{"DEEPSEEK_BASE_URL":f"http://127.0.0.1:{server.server_port}","BEDROCK_MODEL":"","MEMORY_ID":"fixture-memory"}
        ):
            actor = str(uuid.uuid4())
            folder = Path(directory)/actor
            docs = folder/"documents"; docs.mkdir(parents=True)
            ids = [str(uuid.uuid4()) for _ in range(3)]
            server.documents = {"甲":ids[0], "乙":ids[1], "丙":ids[0]}
            for key,title in zip(ids,("FIRST_DOC","SECOND_DOC","PRIVATE_DOC")):
                documents.write_json(documents.metadata_path(docs,key),{"title":title,"content":"example"})
            save(folder,"甲","mention",ids[0]); save(folder,"乙","mention",ids[1])
            save(folder,"丙","auto",ids[0])
            progress = []
            result = agent.run_turn("@甲 @乙 检查资料", "UTC", None, [], actor=actor,api_key="local",
                                    session_id=str(uuid.uuid4()),memories=[{"text":"PARENT_MEMORY_ONLY"}],
                                    project_info="PARENT_PROJECT_ONLY",progress=lambda s,**kw:progress.append((s,kw)))
            self.assertEqual({r["name"]:r["status"] for r in result["agents"]},{"甲":"done","乙":"done","丙":"done"})
            self.assertIn("delegate_agents",result["tools"])
            self.assertTrue(any(s=="delegating" and e.get("agents") for s,e in progress))
            for name,title,excluded in [("甲","FIRST_DOC","SECOND_DOC"),("乙","SECOND_DOC","FIRST_DOC"),("丙","FIRST_DOC","SECOND_DOC")]:
                row = next(r for r in result["agents"] if r["name"] == name)
                self.assertEqual(row["documentSources"], [{"id":server.documents[name], "title":title}])
                observed=[(json.dumps(m,ensure_ascii=False),t) for s,m,t in server.observed if "CHILD_CHECK "+name in s]
                self.assertTrue(observed,name)
                for history,tools in observed:
                    self.assertEqual(tools,{"read_document","list_documents"})
                    self.assertIn(title,history)
                    for token in (excluded,"PRIVATE_DOC","PARENT_PROJECT_ONLY","PARENT_MEMORY_ONLY"):
                        self.assertNotIn(token,history)
            self.assertTrue(all(r["reply"]=="CHILD_VERIFIED" for r in result["agents"]))
