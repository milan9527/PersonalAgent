import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from harness import agent, documents, extensions, registry
from harness.runtime import Runtime


class Registry(unittest.TestCase):
    def test_older_client_cannot_install_the_catalog_by_sending_starter_flag(self):
        with tempfile.TemporaryDirectory() as directory, patch("harness.runtime.STATE", Path(directory)):
            handler = Mock()
            Runtime.execute(handler, {"starterExtensions":True}, "extensions.list", (), "actor", "session")
            rows = handler.send_json.call_args.args[1]["items"]
            self.assertEqual({r["name"] for r in rows if r["installed"]}, set(registry.CORE))
            self.assertTrue(all(r["origin"] == ("agentcore" if r["name"] in registry.CORE else "custom") for r in rows))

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
                const tools = {}; apply({tools:{register:t=>tools[t.name]=t}});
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

    def test_model_sees_four_builtins_and_only_enabled_extensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"agenda.json").write_text("[]")
            def registered():
                (root/"extensions.json").write_text(json.dumps(registry.snapshot(root/"account")))
                script="""import {apply} from './harness/calendar-tools.mjs';
                  import {deepStrictEqual} from 'node:assert';
                  const tools={}; apply({tools:{register:t=>{
                    deepStrictEqual(t.parameters,JSON.parse(JSON.stringify(t.parameters)));
                    tools[t.name]=t.parameters.required;
                  }}});
                  console.log(JSON.stringify(tools));"""
                env={**os.environ,"PERSONAL_ASSISTANT_TURN":tmp,"PERSONAL_DOCUMENT_DIR":tmp,"ENABLE_BROWSER":"1"}
                return json.loads(subprocess.check_output(["node","--input-type=module","-e",script],env=env))
            self.assertEqual(set(registered()),set(registry.CORE))
            registry.manage(root/"account","extensions.change",{"id":"read_skill","op":"install"})
            self.assertIn("read_skill",registered())
            for name in ("aws-context","save_document"):
                registry.manage(root/"account","extensions.change",{"id":name,"op":"install"})
            registry.manage(root/"account","extensions.change",{"id":"save_document","op":"edit",
                "description":"使用默认标题","defaults":{"title":"文档.md"}})
            schema=registered()
            self.assertEqual(set(schema),set(registry.CORE)|{"read_skill","skill_aws_context","save_document"})
            self.assertEqual(schema["save_document"],["content"])
            registry.manage(root/"account","extensions.change",{"id":"aws-context","op":"uninstall"})
            self.assertNotIn("skill_aws_context",registered())

    def test_inventory_matches_runtime_and_changes_apply_per_actor(self):
        source="import {capabilityCatalog} from './harness/calendar-tools.mjs'; console.log(JSON.stringify(capabilityCatalog()));"
        self.assertEqual(json.loads(subprocess.check_output(["node","--input-type=module","-e",source])),registry.CATALOG)
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)/"actor"
            self.assertEqual(set(registry.snapshot(folder)["tools"]),set(registry.CORE))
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
