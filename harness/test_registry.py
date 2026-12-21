import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from harness import agent, documents, extensions, registry, subagents
from harness.runtime import Runtime


class Registry(unittest.TestCase):
    def test_first_read_materializes_settings_and_preserves_a_concurrent_first_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)/"account"
            self.assertEqual(registry.config(folder),{})
            self.assertEqual(json.loads((folder/"extensions.json").read_text()),{})
            self.assertEqual(subagents.profiles(folder),{})
            self.assertEqual(json.loads((folder/"agents.json").read_text()),{})
            saved = {"web_fetch":{"installed":True,"enabled":False}}
            (folder/"extensions.json").write_text(json.dumps(saved))
            # Simulate a client's initial negative lookup after another client published settings.
            with patch.object(Path,"read_text",side_effect=[FileNotFoundError(),json.dumps(saved)]):
                self.assertEqual(registry.config(folder),saved)
            self.assertEqual(json.loads((folder/"extensions.json").read_text()),saved)

    def test_existing_choices_override_basic_defaults_without_rewriting_preferences(self):
        expected = {"web_fetch","list_documents", "search_documents", "read_document", "save_document",
                    "create_office_file", "create_artifact", "recall_memories", "save_memory",
                    "update_memory", "forget_memory"}
        with tempfile.TemporaryDirectory() as directory:
            account = Path(directory)
            settings = account / "extensions.json"
            previous = {
                "read_document":{"installed":True, "enabled":False},
                "forget_memory":{"installed":False, "enabled":False},
                "save_document":{"installed":True, "enabled":True, "defaults":{"title":"笔记.md"}},
                "aws-context":{"installed":True, "enabled":True},
            }
            settings.write_text(json.dumps(previous))
            rows = registry.manage(account, "extensions.list", {})["items"]
            self.assertEqual({r["name"] for r in rows if r["basic"]}, expected)
            enabled = registry.snapshot(account)
            self.assertEqual(set(enabled["tools"]), set(registry.CORE) | (expected - {"read_document", "forget_memory"}))
            self.assertEqual(enabled["tools"]["save_document"]["defaults"], {"title":"笔记.md"})
            self.assertEqual(set(enabled["skills"]), {"aws-context"})
            self.assertEqual(json.loads(settings.read_text()), previous)
            registry.manage(account, "extensions.change", {"id":"read_document", "op":"enable"})
            registry.manage(account, "extensions.change", {"id":"forget_memory", "op":"install"})
            self.assertEqual(set(registry.snapshot(account)["tools"]), set(registry.CORE) | expected)

    def test_older_client_cannot_install_the_catalog_by_sending_starter_flag(self):
        with tempfile.TemporaryDirectory() as directory, patch("harness.runtime.STATE", Path(directory)):
            handler = Mock()
            Runtime.execute(handler, {"starterExtensions":True}, "extensions.list", (), "actor", "session")
            rows = handler.send_json.call_args.args[1]["items"]
            self.assertEqual({r["name"] for r in rows if r["installed"]}, set(registry.CORE) | set(registry.BASIC))
            self.assertTrue(all(r["origin"] == ("harness" if r["name"]=="web_fetch" else "agentcore" if r["name"] in registry.CORE else "custom") for r in rows))

    def test_stock_skill_installs_adapters_and_honors_individual_choices(self):
        with tempfile.TemporaryDirectory() as directory:
            account = Path(directory)
            def toggle(name, op):
                registry.manage(account, "extensions.change", {"id":name, "op":op})
                return registry.snapshot(account)
            active = toggle("a-stock-data", "install")
            self.assertIn("a-stock-data", active["skills"])
            self.assertTrue({"a_stock_quote", "a_stock_kline"} <= active["tools"].keys())
            toggle("a_stock_quote", "uninstall")
            self.assertNotIn("a_stock_kline", toggle("a-stock-data", "disable")["tools"])
            active = toggle("a-stock-data", "enable")
            self.assertNotIn("a_stock_quote", active["tools"])
            self.assertIn("a_stock_kline", active["tools"])
            self.assertNotIn("a_stock_kline", toggle("a-stock-data", "uninstall")["tools"])

    def test_stock_skill_uses_account_guide_and_respects_disabled_quote(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            account = root / "actor"
            for name, op in [("a-stock-data", "install"), ("a_stock_quote", "disable")]:
                registry.manage(account, "extensions.change", {"id":name, "op":op})
            registry.manage(account, "extensions.change", {"id":"a-stock-data", "op":"edit",
                "description":"我的行情", "content":"# 我的行情指南\n数据时间用北京时间。"})
            (root / "agenda.json").write_text("[]")
            (root / "extensions.json").write_text(json.dumps(registry.snapshot(account)))
            script = """import {apply} from './harness/calendar-tools.mjs';
                const tools = {}; apply({web:{registerFetchProvider:()=>{}},tools:{include:()=>{},register:t=>tools[t.name]=t}});
                console.log(JSON.stringify(await tools.skill_a_stock_data.execute({action:'overview'})));"""
            env = {**os.environ, "PERSONAL_ASSISTANT_TURN":directory, "PERSONAL_DOCUMENT_DIR":directory,
                   "PERSONAL_APP_ROOT":str(agent.ROOT), "PATH":str(Path(sys.executable).parent)+os.pathsep+os.environ["PATH"]}
            result = json.loads(subprocess.check_output(["node","--input-type=module","-e",script], cwd=agent.ROOT, env=env))
            self.assertEqual(result["status"], "disabled")
            self.assertIn("数据时间用北京时间", result["guide"])
            calls = [json.loads(line)["tool"] for line in (root/"receipts.jsonl").read_text().splitlines()]
            self.assertEqual(calls, ["skill_a_stock_data"])

    def test_explicit_attachment_from_account_without_file_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            data=Path(directory)
            doc=documents.upload(data,{"title":"摘录.txt","content":"红梅-735"})
            prompt="检查编号\n\n附件（我的文件）："+doc["id"]+" 摘录.txt\n请用 read_document 阅读这个文件。"
            self.assertIn("红梅-735",agent.selected_attachment(prompt,data))
            with self.assertRaises(ValueError):
                agent.selected_attachment(prompt,data/"someone-else")
            self.assertEqual(agent.selected_attachment("一般问题",data),"一般问题")

    def test_model_sees_builtin_basic_and_enabled_optional_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"agenda.json").write_text("[]")
            def registered(question=""):
                profile = registry.snapshot(root/"account")
                (root/"extensions.json").write_text(json.dumps({**profile,"webRequest":question}))
                script="""import {apply} from './harness/calendar-tools.mjs';
                  import {deepStrictEqual} from 'node:assert';
                  const tools={}; apply({web:{registerFetchProvider:()=>{tools.web_fetch=["url"]}},tools:{include:()=>{},register:t=>{
                    deepStrictEqual(t.parameters,JSON.parse(JSON.stringify(t.parameters)));
                    tools[t.name]=t.parameters.required;
                  }}});
                  console.log(JSON.stringify(tools));"""
                env={**os.environ,"PERSONAL_ASSISTANT_TURN":tmp,"PERSONAL_DOCUMENT_DIR":tmp,"ENABLE_BROWSER":"1","MEMORY_ID":"test-memory"}
                return json.loads(subprocess.check_output(["node","--input-type=module","-e",script],env=env))
            self.assertEqual(set(registered()),(set(registry.CORE) - {"read_webpage"}) | set(registry.BASIC))
            registry.manage(root/"account","extensions.change",{"id":"read_skill","op":"install"})
            self.assertIn("read_skill",registered())
            registry.manage(root/"account","extensions.change",{"id":"aws-context","op":"install"})
            registry.manage(root/"account","extensions.change",{"id":"save_document","op":"edit",
                "description":"使用默认标题","defaults":{"title":"文档.md"}})
            schema=registered()
            self.assertEqual(set(schema),(set(registry.CORE) - {"read_webpage"}) | set(registry.BASIC) | {"read_skill","skill_aws_context"})
            self.assertEqual(schema["save_document"],["content"])
            registry.manage(root/"account","extensions.change",{"id":"aws-context","op":"uninstall"})
            self.assertNotIn("skill_aws_context",registered())
            question = "请用浏览器打开网页"
            expected_tools = set(registered(question))
            self.assertTrue(registry.BUILTINS.keys() <= expected_tools)
            for name in registry.BUILTINS:
                registry.manage(root/"account","extensions.change",{"id":name,"op":"disable"})
                self.assertEqual(set(registered(question)),expected_tools-{name})
                registry.manage(root/"account","extensions.change",{"id":name,"op":"enable"})
            self.assertEqual(set(registered(question)),expected_tools)

    def test_builtin_switches_are_per_account_and_subagents_use_their_own_grants(self):
        with tempfile.TemporaryDirectory() as tmp:
            account = Path(tmp)/"actor"
            for name in registry.BUILTINS:
                result = registry.manage(account,"extensions.change",{"id":name,"op":"disable"})
                row = next(item for item in result["items"] if item["name"]==name)
                self.assertTrue(row["installed"])
                self.assertFalse(row["enabled"])
                for op in ("uninstall","edit"):
                    with self.assertRaises(ValueError):
                        registry.manage(account,"extensions.change",{"id":name,"op":op})
            self.assertTrue(registry.BUILTINS.keys().isdisjoint(registry.snapshot(account)["tools"]))
            self.assertTrue(registry.BUILTINS.keys() <= registry.snapshot(Path(tmp)/"other")["tools"].keys())
            self.assertTrue(registry.BUILTINS.keys() <= set(subagents.manage(account,"agents.list",{})["tools"]))
            grants = {"tools":["web_fetch"], "skills":[]}
            actual = subagents.access(grants,registry.snapshot(account,for_subagent=True))
            self.assertEqual(set(actual["tools"]),{"web_fetch"})

    def test_inventory_matches_runtime_and_changes_apply_per_actor(self):
        source="import {capabilityCatalog} from './harness/calendar-tools.mjs'; console.log(JSON.stringify(capabilityCatalog()));"
        self.assertEqual(json.loads(subprocess.check_output(["node","--input-type=module","-e",source])),registry.CATALOG)
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)/"actor"
            self.assertEqual(set(registry.snapshot(folder)["tools"]),set(registry.CORE) | set(registry.BASIC))
            self.assertEqual(registry.snapshot(folder)["skills"],{})
            def change(name,op,**kw):
                return registry.manage(folder,"extensions.change",{"id":name,"op":op,**kw})
            for name in registry.CORE:
                with self.assertRaises(ValueError):
                    change(name,"uninstall")
            change("a_stock_kline","install")
            change("a_stock_kline","edit",description="近五周",defaults={"count":5,"period":"week"})
            with self.assertRaises(ValueError):
                change("a_stock_kline","edit",description="error",defaults={"count":False})
            change("aws-context","install")
            change("aws-context","edit",description="自定义指南",content="# 使用指南\n确认号 WILLOW-731")
            active=registry.snapshot(folder)
            self.assertEqual(active["tools"]["a_stock_kline"]["defaults"],{"count":5,"period":"week"})
            turn=Path(tmp)/"turn";turn.mkdir()
            (turn/"extensions.json").write_text(json.dumps(active))
            with patch.dict(os.environ,{"PERSONAL_ASSISTANT_TURN":str(turn)}):
                self.assertIn("WILLOW-731",extensions.read_skill("aws-context")["text"])
                with self.assertRaises(ValueError):
                    extensions.aws_agentic("guide")
            change("a_stock_kline","disable")
            change("aws-context","uninstall")
            self.assertNotIn("a_stock_kline",registry.snapshot(folder)["tools"])
            self.assertNotIn("aws-context",registry.snapshot(folder)["skills"])
            self.assertEqual(registry.snapshot(Path(tmp)/"another")["skills"],{})
            change("aws-context","install")
            self.assertNotIn("WILLOW-731",registry.manage(folder,"extensions.detail",{"id":"aws-context"})["content"])
