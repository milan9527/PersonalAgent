import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from botocore.exceptions import EndpointConnectionError

from harness import bedrock, search, skill_routing


class Search(unittest.TestCase):
    @patch("harness.search.boto3.client")
    def test_empty_results_never_count_as_evidence(self, client):
        client.return_value.invoke_web_search.return_value = {"results":[{"text":"Privacy Terms"}]}
        self.assertEqual(search.search("term", "web")["status"], "no_results")

    @patch("harness.search.aws_docs")
    @patch("harness.search.boto3.client")
    def test_aws_fallback_and_domain_filter(self, client, docs):
        client.return_value.invoke_web_search.return_value = {"results":[
            {"title":"Fake source","url":"https://aws.amazon.com.example.org/","text":"unrelated"}]}
        docs.return_value = [{"title":"Guide","url":"https://docs.aws.amazon.com/context/","excerpt":"AWS Context"}]
        result = search.search("什么是aws context")
        self.assertEqual(result["source"], "AWS Knowledge")
        self.assertEqual(result["results"], docs.return_value)
        self.assertIn("domainFilter",client.return_value.invoke_web_search.call_args.kwargs["filters"])
        docs.reset_mock()
        self.assertEqual(search.search("AWS Context","aws",allow_aws_fallback=False)["status"],"no_results")
        docs.assert_not_called()

    @patch("harness.search.boto3.client")
    def test_alternate_query_keeps_both_rankings_and_requested_domain(self, client):
        def answer(**options):
            self.assertEqual(options["filters"]["domainFilter"]["include"], ["example.org"])
            paths = ["zh", "guide#intro", "wrong"] if options["searchQuery"] == "博物馆" else ["official", "guide#hours"]
            return {"results":[{"title":p, "text":"介绍", "url":"https://www.example.org/" + p} for p in paths]
                    + [{"title":"外站", "text":"same name", "url":"https://example.org.other.net/"}]}
        client.return_value.invoke_web_search.side_effect = answer
        result = search.search("博物馆", "web", alternate_query="museum", domains=["EXAMPLE.org"])
        self.assertEqual(result["queries"], ["博物馆", "museum"])
        self.assertEqual([r["title"] for r in result["results"]], ["zh", "official", "guide#intro", "wrong"])

    @patch("harness.search.boto3.client")
    def test_failure_of_one_query_preserves_the_other(self, client):
        def answer(**options):
            if options["searchQuery"] == "东馆":
                raise EndpointConnectionError(endpoint_url="https://example.org")
            return {"results":[{"title":"East","text":"Hours","url":"https://example.org/east"}]}
        client.return_value.invoke_web_search.side_effect = answer
        result = search.search("东馆", "web", alternate_query="East")
        self.assertEqual(result["results"][0]["title"],"East")
        client.return_value.invoke_web_search.reset_mock()
        self.assertEqual(search.search("East", "web", alternate_query=" EAST ")["queries"], ["East"])
        client.return_value.invoke_web_search.assert_called_once()

    @patch("harness.search.aws_docs")
    @patch("harness.search.boto3.client")
    def test_domain_restriction_survives_aws_fallback(self, client, docs):
        client.return_value.invoke_web_search.return_value = {"results":[]}
        docs.return_value = [{"title":"Product","excerpt":"Summary","url":"https://aws.amazon.com/service"}]
        self.assertEqual(search.search("AWS 服务", "aws", domains=["docs.aws.amazon.com"])["status"], "no_results")
        with self.assertRaises(ValueError):
            search.search("官网", "web", domains=["https://example.org/path"])


class Converse(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.receipts = Path(tmp.name) / "receipts.jsonl"
        self.stock = "skill_a_stock_data"
        self.context = "skill_aws_context"
        self.roles = {self.stock: ["stock-role"], self.context: ["context-role"]}
        self.scope = skill_routing.TurnSkills("什么是 AWS Context？", self.roles, set(), self.receipts)
        tools = [{"name": name, "description": "编辑后的技能说明", "input_schema": {"type": "object"}}
                 for name in (self.stock, self.context, "search_web")]
        tools.append({"name": "delegate_agents", "description": "delegate", "input_schema": {"type": "object",
                      "properties": {"ids": {"items": {"enum": ["stock-role", "context-role", "other-role"]}}}}})
        self.body = {"max_tokens": 512, "tools": tools, "messages": [{"role": "user", "content": "question"}]}

    def config(self):
        return bedrock.converse_request(self.body, "model", self.scope)["toolConfig"]

    def receipt(self, tool, result):
        with self.receipts.open("a") as stream:
            stream.write(json.dumps({"tool": tool, "result": result}) + "\n")

    @patch("harness.skill_routing.skill_intent")
    def test_skills_precede_general_tools_and_delegation_checks_actual_execution(self, intent):
        intent.return_value = ([self.context, self.stock], False)
        result = self.config()
        self.assertEqual(result["toolChoice"], {"any": {}})
        self.assertEqual([t["toolSpec"]["name"] for t in result["tools"]], [self.context, "delegate_agents"])
        ids = result["tools"][1]["toolSpec"]["inputSchema"]["json"]["properties"]["ids"]
        self.assertEqual(ids["items"]["enum"], ["context-role"])
        self.assertEqual(intent.call_args.args[2][self.context], "编辑后的技能说明")
        self.receipt("delegate_agents", {"agents": [{"id": "context-role", "status": "done", "tools": ["search_web"]}]})
        self.assertEqual(self.config()["toolChoice"], {"tool": {"name": self.context}})
        self.receipt(self.context, {"status": "ok"})
        self.assertEqual(self.config()["tools"][0]["toolSpec"]["name"], self.stock)
        self.receipt(self.stock, {"status": "unavailable"})
        self.assertNotIn("toolChoice", self.config())
        intent.assert_called_once()

    @patch("harness.skill_routing.skill_intent")
    def test_followups_stay_with_context_and_completed_children_do_not_repeat(self, intent):
        intent.return_value = ([self.context], True)
        self.assertEqual(self.config()["toolChoice"], {"tool": {"name": self.context}})
        self.scope = skill_routing.TurnSkills("追问", self.roles, {self.context}, self.receipts)
        self.assertNotIn("toolChoice", self.config())
        self.scope.completed.clear()
        self.scope.pending = None
        self.receipt("delegate_agents", {"agents": [{"id": "context-role", "status": "done", "usedSkills": [self.context]}]})
        self.assertNotIn("toolChoice", self.config())

    @patch("harness.skill_routing.skill_intent")
    def test_unrelated_disabled_and_explicit_source_requests(self, intent):
        self.scope.question = "只用网页看A股行情"
        self.assertNotIn("toolChoice", self.config())
        intent.assert_not_called()
        self.scope.question = "看A股行情"
        self.scope.pending = None
        self.scope.roles = {self.stock: []}
        self.assertEqual(self.config()["toolChoice"], {"tool": {"name": self.stock}})
        intent.assert_not_called()
        self.body["tools"] = [t for t in self.body["tools"] if t["name"] != self.stock]
        self.scope.pending = None
        self.assertNotIn("toolChoice", self.config())
        intent.assert_not_called()
        self.scope.roles = self.roles
        self.scope.question = "帮我翻译这句话"
        intent.return_value = ([], False)
        self.assertNotIn("toolChoice", self.config())
        self.assertNotIn(self.stock, intent.call_args.args[2])

    @patch("harness.skill_routing.skill_intent", return_value=(["skill_aws_context"], False))
    def test_validation_error_before_receipt_releases_the_other_tools(self, intent):
        self.assertIn("toolChoice", self.config())
        self.body["messages"].extend([
            {"role": "assistant", "content": [{"type": "tool_use", "id": "x", "name": self.context, "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "invalid", "is_error": True}]},
        ])
        self.assertNotIn("toolChoice", self.config())
        intent.assert_called_once()

    def test_turn_scopes_do_not_leak_between_parent_and_child(self):
        with patch.dict(os.environ, {"DEEPSEEK_BASE_URL": "http://localhost:8080"}):
            with skill_routing.model_route(self.scope) as parent:
                key = parent.rsplit("/", 1)[1]
                with skill_routing.model_route(self.roles) as child:
                    self.assertNotEqual(parent, child)
                    self.assertIs(skill_routing.lookup(key), self.scope)
                self.assertIsNone(skill_routing.lookup(child.rsplit("/", 1)[1]))
            self.assertIsNone(skill_routing.lookup(key))

    def test_tool_history_and_interleaved_stream(self):
        msgs=[{"role":"user","content":"search"},{"role":"assistant","content":[
            {"type":"tool_use","name":"search_web","id":"call_1","input":{"query":"term"}}]},
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"call_1","content":"no results"}]}]
        request=bedrock.converse_request({"messages":msgs,"max_tokens":1024},"model")
        self.assertEqual(request["messages"][-1]["content"][0]["toolResult"]["toolUseId"],"call_1")
        events=list(bedrock.message_events([
            {"messageStart":{"role":"assistant"}},
            {"contentBlockDelta":{"contentBlockIndex":0,"delta":{"reasoningContent":{}}}},
            {"contentBlockStop":{"contentBlockIndex":0}},
            {"contentBlockStart":{"contentBlockIndex":1,"start":{"toolUse":{"toolUseId":"t","name":"lookup"}}}},
            {"contentBlockDelta":{"contentBlockIndex":1,"delta":{"toolUse":{"input":"{}"}}}},
            {"contentBlockStop":{"contentBlockIndex":1}},
            {"messageStop":{"stopReason":"tool_use"}},
            {"metadata":{"usage":{"inputTokens":37,"outputTokens":8}}}], "model"))
        self.assertEqual([e["index"] for e in events if "index" in e],[0,0,0])
        self.assertEqual(events[-2]["delta"]["stop_reason"],"tool_use")
        self.assertEqual(events[-2]["usage"]["output_tokens"],8)

    def test_partial_stream_is_an_error(self):
        with self.assertRaises(RuntimeError):
            list(bedrock.message_events([{"messageStart":{"role":"assistant"}}],"model"))
