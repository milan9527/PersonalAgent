import json
import os
import unittest
from unittest.mock import MagicMock, patch

from backend.api import runtime_trace
from harness import extensions


class Extensions(unittest.TestCase):
    def test_hotspot_sources_keep_trade_dates_separate_from_retrieval_times(self):
        day = "2026-12-11"
        row = {"name":"示例甲","code":"600641","reason":"设备+芯片+芯片","date":day}
        themes = {"errocode":0,"date":day,"data":[row,{**row,"code":"000001","date":"2026-12-10"}]}
        ranks = {"status_code":0,"data":{"stock_list":[
            {"code":"002242","name":"示例乙","order":2,"rise_and_fall":-3.1},
            {"code":"600641","name":"示例甲","order":1,"tag":{"concept_tag":["芯片"]}}]}}
        responses = [json.dumps(themes,ensure_ascii=False).encode("gb18030"),json.dumps(ranks).encode()]
        with patch.object(extensions,"fetch",side_effect=responses):
            strong = extensions.stock_screen("themes",1)
            popular = extensions.stock_screen("popular",1)
        self.assertEqual((strong["status"],strong["total"],strong["trade_date"]),("ok",1,day))
        self.assertEqual(strong["theme_counts"],{"设备":1})
        self.assertEqual(strong["stocks"][0]["symbol"],"sh600641")
        self.assertEqual((popular["total"],popular["stocks"][0]["rank"],popular["stocks"][0]["concepts"]),(2,1,["芯片"]))
        self.assertNotIn("trade_date", popular)
        self.assertTrue(popular["retrieved_at"].endswith("+08:00"))

    def test_empty_or_failed_hotspot_feeds_provide_no_evidence(self):
        with patch.object(extensions,"fetch",return_value=b'{"errocode":0,"data":[]}'):
            self.assertEqual(extensions.stock_screen("themes")["status"],"no_results")
        with patch.object(extensions,"fetch",return_value=b'{"status_code":1}'), self.assertRaises(ValueError):
            extensions.stock_screen("popular")

    def test_skill_page_and_file_scope(self):
        first = extensions.read_skill("a-stock-data")
        second = extensions.read_skill("a-stock-data", offset=first["next_offset"])
        full = (extensions.SKILLS/"a-stock-data"/"SKILL.md").read_text()
        self.assertEqual(first["text"]+second["text"],full[:second["next_offset"]])
        with self.assertRaises(ValueError):
            extensions.read_skill("aws-context","../a-stock-data/SKILL.md")
        self.assertIn("references/connecting.md",extensions.read_skill("aws-context")["files"])

    def test_agentic_guides_and_live_status(self):
        guide = extensions.dispatch("aws_agentic",{"action":"guide","topic":"runtime"})
        self.assertEqual((guide["file"],guide["skill"]),("services/runtime/README.md","aws-agentic-ai"))
        with self.assertRaises(ValueError):
            extensions.aws_agentic("guide",topic="../aws-context")
        control = MagicMock()
        control.meta.region_name = "us-east-1"
        control.get_agent_runtime_endpoint.return_value = {"name":"DEFAULT","status":"READY","liveVersion":"12"}
        control.get_memory.return_value = {"memory":{"status":"ACTIVE","eventExpiryDuration":30}}
        with patch.dict("os.environ",{"PERSONAL_RUNTIME_ID":"current","MEMORY_ID":"own-memory"}), patch("boto3.client",return_value=control):
            result = extensions.dispatch("aws_agentic",{"action":"status"})
        control.get_agent_runtime_endpoint.assert_called_once_with(agentRuntimeId="current",endpointName="DEFAULT")
        control.get_memory.assert_called_once_with(memoryId="own-memory")
        self.assertEqual(result["runtime"]["live_version"],"12")
        self.assertEqual(result["memory"]["event_expiry_days"],30)

    def test_quote_uses_exchange_timestamp(self):
        fields = [""]*35
        for i,value in {1:"贵州茅台",2:"600519",3:"1542",4:"1525.52",30:"20261211161459",32:"1.08"}.items():
            fields[i] = value
        with patch.object(extensions,"fetch",return_value=('v_sh600519="'+"~".join(fields)+'";').encode("gbk")):
            quote = extensions.stock("a_stock_quote","sh600519")
            self.assertEqual("2026-12-11T16:14:59+08:00",quote["as_of"])
            with self.assertRaises(ValueError):
                extensions.stock("a_stock_quote","sz000001")
            with self.assertRaises(ValueError):
                extensions.stock("a_stock_quote","sz600519")

    def test_missing_adjusted_series(self):
        data = {"data":{"sh600519":{"qfqday":[],"day":[["2026-12-11",1,2,3,1,100]]}}}
        with patch.object(extensions,"fetch",return_value=json.dumps(data).encode()):
            with self.assertRaises(ValueError):
                extensions.stock("a_stock_kline","sh600519")

    def test_signed_mcp_session_and_document_sources(self):
        url="https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/what-is-bedrock-agentcore.html"
        docs=[{"status":"SUCCESS","url":url},{"status":"ERROR","url":"https://example.com"}]
        result={"result":{"content":[{"type":"text","text":json.dumps({"content":{"result":docs}})}]}}
        with patch.object(extensions,"mcp_request",side_effect=[({"result":{}},"mcp-session"),({},None),(result,None)]) as request:
            r=extensions.aws_mcp("aws___read_documentation",{"requests":[{"url":url}]})
            self.assertEqual([x["url"] for x in r["sources"]],[url])
            self.assertEqual([c.args[0] for c in request.call_args_list],["initialize","notifications/initialized","tools/call"])
            self.assertEqual(request.call_args.args[-1],"mcp-session")
        with self.assertRaises(ValueError):
            extensions.aws_mcp("aws___run_script",{})

    def test_ecs_trace_context_matches_exported_parent(self):
        client=MagicMock()
        client.put_trace_segments.return_value={}
        with patch("backend.api.boto3.client",return_value=client), self.assertRaises(ValueError):
            with runtime_trace("test-session") as headers:
                raise ValueError("example")
        segment=json.loads(client.put_trace_segments.call_args.kwargs["TraceSegmentDocuments"][0])
        _,epoch,suffix=segment["trace_id"].split("-")
        self.assertEqual(headers["traceParent"],f"00-{epoch}{suffix}-{segment['id']}-01")
        self.assertEqual(headers["baggage"],"session.id=test-session")
        self.assertTrue(segment["fault"])

    def test_interpreter_stops_on_failure(self):
        client=MagicMock()
        client.start_code_interpreter_session.return_value={"sessionId":"test"}
        client.invoke_code_interpreter.side_effect=RuntimeError("test")
        with patch.dict(os.environ, {"CODE_INTERPRETER_ID":"configured-interpreter"}), patch("boto3.client",return_value=client):
            with self.assertRaises(RuntimeError):
                extensions.interpret("print(1)")
        for method in (client.start_code_interpreter_session, client.invoke_code_interpreter, client.stop_code_interpreter_session):
            self.assertEqual(method.call_args.kwargs["codeInterpreterIdentifier"], "configured-interpreter")
        self.assertEqual(client.stop_code_interpreter_session.call_args.kwargs["sessionId"],"test")
