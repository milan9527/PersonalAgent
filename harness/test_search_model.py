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
    def test_market_routing_applies_only_to_current_overview_and_first_model_step(self):
        for prompt in ("a股行情怎么样", "看 A 股行情", "看看今天的沪深大盘", "今天A股三大指数收盘如何？"):
            self.assertTrue(agent.market_overview_request(prompt), prompt)
        for prompt in ("什么是 A 股", "A股行情工具怎么卸载", "只用网页看A股行情", "上月A股行情",
                       "A股贵州茅台行情", "不用工具，聊聊大盘", "看美股大盘", "看看"*6000):
            self.assertFalse(agent.market_overview_request(prompt), prompt)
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
