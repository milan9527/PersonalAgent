import json
import tempfile
import unittest
import uuid
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from harness import mcp_connections as mcp, registry, subagents


class Transport(unittest.TestCase):
    @patch("harness.mcp_connections.urllib3.HTTPSConnectionPool")
    @patch("harness.mcp_connections.socket.getaddrinfo")
    def test_dns_checks_every_address_before_connecting(self, resolve, pool):
        resolve.return_value = [(None,None,None,None,("8.8.8.8",443)),(None,None,None,None,("127.0.0.1",443))]
        with self.assertRaisesRegex(ValueError,"公开网络地址"), mcp.RemoteMcp("https://example.com/mcp"):
            pass
        pool.assert_not_called()

    @patch("harness.mcp_connections.urllib3.HTTPSConnectionPool")
    @patch("harness.mcp_connections.socket.getaddrinfo")
    def test_negotiates_session_auth_and_streamable_response(self, resolve, pool):
        resolve.return_value = [(None,None,None,None,("8.8.8.8",443))]
        messages = []
        def send(verb, path, body, headers, **options):
            self.assertEqual(path,"/mcp?project=docs")
            self.assertEqual(headers["Authorization"],"Bearer example-token")
            self.assertFalse(options["redirect"])
            args = json.loads(body) if body else {}
            messages.append((verb,args.get("method")))
            reply = MagicMock(status=200,headers={"Content-Type":"text/event-stream"})
            if args.get("method") == "initialize":
                reply.headers["Mcp-Session-Id"] = "session"
                result = {"protocolVersion":mcp.PROTOCOLS[0],"capabilities":{"tools":{}}}
            else:
                self.assertEqual(headers["Mcp-Session-Id"],"session")
                self.assertEqual(headers["MCP-Protocol-Version"],mcp.PROTOCOLS[0])
                result = {"tools":[]}
            event = {"jsonrpc":"2.0","id":args.get("id"),"result":result}
            reply.readline = BytesIO(b": ping\n\ndata: "+json.dumps(event).encode()+b"\n\n").readline
            return reply
        pool.return_value.urlopen.side_effect = send
        self.assertEqual(mcp.discover("https://example.com/mcp?project=docs","example-token"),{})
        pool.assert_called_once()
        self.assertEqual(pool.call_args.args,("8.8.8.8",))
        self.assertEqual(pool.call_args.kwargs["assert_hostname"],"example.com")
        self.assertEqual(messages,[("POST","initialize"),("POST","notifications/initialized"),("POST","tools/list"),("DELETE",None)])


class Grants(unittest.TestCase):
    @patch("harness.mcp_connections.secret_store")
    @patch("harness.mcp_connections.discover")
    def test_account_scoped_grants_credentials_and_revocation(self, discover, store):
        schema = {"type":"object","properties":{"term":{"type":"string"}},"required":["term"]}
        discover.return_value = {"lookup":{"name":"lookup","description":"Read reference","schema":schema}}
        store.return_value.get_secret_value.return_value = {"SecretString":"example-token-01"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ",{"MCP_SECRET_PREFIX":"test/mcp"}):
            folder, other = [Path(tmp)/str(uuid.uuid4()) for _ in range(2)]
            id_ = str(uuid.uuid4())
            body = {"id":id_,"url":"https://example.com/mcp","token":"example-token-01","name":"Reference"}
            added = mcp.manage(folder,"mcp.add",body)["items"][0]
            tool = added["tools"][0]["id"]
            self.assertFalse(added["tools"][0]["enabled"])
            self.assertNotIn("example-token-01",(folder/"mcp.json").read_text())
            self.assertNotIn("example-token-01",json.dumps(added))
            self.assertEqual(registry.snapshot(folder)["tools"].get(tool),None)
            with self.assertRaises(ValueError):
                mcp.manage(other,"mcp.configure",{"id":id_,"revision":1,"enabled":True,"tools":["lookup"]})
            mcp.manage(folder,"mcp.configure",{"id":id_,"revision":1,"enabled":True,"tools":["lookup"]})
            active = registry.snapshot(folder)
            descriptor = active["tools"][tool]["mcp"]
            self.assertEqual(descriptor["schema"],schema)
            self.assertIn(tool,subagents.access({"tools":[tool],"skills":[]},active)["tools"])
            self.assertNotIn(tool,subagents.access({"tools":[],"skills":[]},active)["tools"])
            with patch("harness.mcp_connections.RemoteMcp") as remote:
                remote.return_value.__enter__.return_value.rpc.return_value = {"content":[{"type":"text","text":"result example-token-01"}]}
                self.assertEqual(mcp.call(folder,descriptor,{"term":"example"})["output"],"result [REDACTED]")
                remote.assert_called_once_with(body["url"],body["token"])
            discover.return_value["lookup"]["schema"] = {"type":"object","properties":{}}
            refreshed = mcp.manage(folder,"mcp.refresh",{"id":id_,"revision":2})["items"][0]
            self.assertFalse(refreshed["tools"][0]["enabled"])
            with self.assertRaisesRegex(ValueError,"权限已变更"):
                mcp.call(folder,descriptor,{"term":"example"})
            mcp.manage(folder,"mcp.remove",{"id":id_,"revision":3})
            store.return_value.delete_secret.assert_called_once_with(
                SecretId=f"test/mcp/{folder.name}/{id_}",ForceDeleteWithoutRecovery=True)
