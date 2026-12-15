import unittest
from unittest.mock import patch

from harness import agent, bedrock, search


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


class Converse(unittest.TestCase):
    def test_market_routing_applies_to_data_and_only_the_first_model_step(self):
        for prompt in ("看 A 股行情", "上月A股行情", "600519最近的现金流", "沪深龙虎榜", "A股公告"):
            self.assertEqual(agent.stock_route(prompt), bedrock.STOCK_ROUTE, prompt)
        for prompt in ("只用网页看A股行情", "只用附件做分析", "不用工具，聊聊大盘"):
            self.assertIsNone(agent.stock_route(prompt), prompt)
        for prompt in ("万华化学的销售毛利率呢", "那上一期呢", "看美股大盘", "A股行情工具怎么卸载"):
            self.assertEqual(agent.stock_route(prompt), bedrock.STOCK_INTENT_ROUTE, prompt)
        tool = {"name":"skill_a_stock_data", "description":"查询行情", "input_schema":{"type":"object"}}
        body = {"max_tokens":256,
                "tools":[tool], "messages":[{"role":"user", "content":"a股行情怎么样"}]}
        self.assertNotIn("toolChoice", bedrock.converse_request(body, "model")["toolConfig"])
        def config():
            return bedrock.converse_request(body, "model", "skill_a_stock_data")["toolConfig"]
        self.assertEqual(config()["toolChoice"]["tool"]["name"], tool["name"])
        body["tools"] = [{**tool, "name":"search_web"}]
        self.assertNotIn("toolChoice", config())
        body["tools"] = [tool]
        body["messages"].extend([
            {"role":"assistant", "content":[{"type":"tool_use","name":tool["name"],"id":"call","input":{}}]},
            {"role":"user", "content":[{"type":"tool_result","tool_use_id":"call","content":"ok"}]}])
        self.assertNotIn("toolChoice", config())

    def test_stock_delegation_and_semantic_followup_scope(self):
        stock, web = "skill_a_stock_data", "search_web"
        def request(decision):
            tools = [{"name": name, "description": name, "input_schema": {"type": "object"}} for name in (stock, web)]
            tools.append({"name": "delegate_agents", "description": "delegate", "input_schema": {"type": "object",
                          "properties": {"ids": {"items": {"enum": ["stock-role", "other-role"]}}}}})
            body = {"max_tokens": 512, "tools": tools, "messages": [{"role": "user", "content": "上一期呢"}]}
            return bedrock.converse_request(body, "model", stock, lambda *_: decision, ["stock-role"])["toolConfig"]
        self.assertNotIn("toolChoice", request("OTHER"))
        self.assertEqual(request("FOLLOWUP")["toolChoice"], {"tool": {"name": stock}})
        selected = request("STOCK")
        self.assertEqual(selected["toolChoice"], {"any": {}})
        self.assertEqual([s["toolSpec"]["name"] for s in selected["tools"]], [stock, "delegate_agents"])
        schema = selected["tools"][-1]["toolSpec"]["inputSchema"]["json"]["properties"]["ids"]
        self.assertEqual(schema["items"]["enum"], ["stock-role"])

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
