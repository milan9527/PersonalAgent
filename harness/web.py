"""Read public pages in AgentCore Code Interpreter or render them with Browser."""
import ipaddress
import json
import os
import socket
import sys
from contextlib import closing
from time import monotonic
from urllib.parse import urlparse

import boto3
import websocket
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest


def public_url(url):
    target = urlparse(url)
    if target.scheme != "https" or not target.hostname or target.username or target.password or target.port not in (None,443):
        raise ValueError("需要公开 HTTPS 网页。")
    addresses = socket.getaddrinfo(target.hostname,443,type=socket.SOCK_STREAM)
    if not all(ipaddress.ip_address(x[4][0]).is_global for x in addresses):
        raise ValueError("需要公开 HTTPS 网页。")


def static_page(url):
    """Runs inside AgentCore Code Interpreter's public sandbox."""
    from bs4 import BeautifulSoup
    from urllib.error import HTTPError
    from urllib.parse import urljoin
    from urllib.request import HTTPRedirectHandler, Request, build_opener

    class PublicRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            public_url(newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    try:
        public_url(url)
        request = Request(url, headers={"User-Agent":"PersonalAgent/1.0", "Accept":"text/html, application/json, text/plain, */*;q=0.2"})
        with build_opener(PublicRedirect()).open(request, timeout=10) as response:
            final = response.geturl()
            mime = response.headers.get_content_type()
            charset = response.headers.get_content_charset()
            raw = response.read(500_001)
    except ValueError:
        return {"status":"invalid", "message":"需要公开 HTTPS 网址。"}
    except HTTPError as error:
        return {"status":"restricted" if error.code in (401,403,429) else "unavailable", "message":f"HTTP {error.code}"}
    incomplete = len(raw) > 500_000
    raw = raw[:500_000]
    links = []
    title = final
    if mime in ("text/html","application/xhtml+xml"):
        soup = BeautifulSoup(raw, "html.parser", from_encoding=charset)
        if soup.title:
            title = soup.title.get_text(" ", strip=True)[:240] or title
        root = soup.find("main") or soup.find("article") or soup.body or soup
        for hidden in root.select("script, style, template, noscript, svg, [hidden]"):
            hidden.decompose()
        for tag in root.find_all("a", href=True):
            address = urljoin(final, tag["href"])
            label = tag.get_text(" ", strip=True)
            if label and address.startswith("https://") and len(address) <= 480:
                links.append({"title":label[:90],"url":address})
                if len(links) == 8:
                    break
        text = root.get_text(" ", strip=True)
    elif mime.startswith("text/") or mime.endswith(("json","xml")):
        text = raw.decode(charset or "utf-8", errors="replace").strip()
    else:
        return {"status":"unavailable","url":final,"message":"该响应未提供网页文本。"}
    return {"status":"ok" if text else "unavailable", "url":final, "title":title, "text":text[:6500],
            "links":links, "truncated":incomplete or len(text)>6500}


def interpreter_page(url):
    import inspect
    from harness.extensions import interpret
    if not isinstance(url,str) or len(url)>2048 or not url.startswith("https://"):
        return {"status":"invalid","message":"需要公开 HTTPS 网址。"}
    code = ("import ipaddress, json, socket\nfrom urllib.parse import urlparse\n" + inspect.getsource(public_url)
            + "\n" + inspect.getsource(static_page) + f"\nprint(json.dumps(static_page({url!r}), ensure_ascii=False))")
    try:
        result = interpret(code)
        if result["status"] == "ok" and not result["truncated"]:
            return json.loads(result["output"])
    except (OSError, RuntimeError, ValueError):
        pass
    return {"status":"unavailable","message":"解释器未能读取该页面。"}


def browse(url):
    public_url(url)
    session = boto3.Session()
    client = session.client("bedrock-agentcore")
    browser = "aws.browser.v1"
    trace_args = {"traceParent":os.environ["PERSONAL_TRACE_PARENT"]} if os.getenv("PERSONAL_TRACE_PARENT") else {}
    run = client.start_browser_session(browserIdentifier=browser,sessionTimeoutSeconds=90,**trace_args)
    try:
        endpoint = run["streams"]["automationStream"]["streamEndpoint"]
        req = AWSRequest(method="GET",url=endpoint.replace("wss://","https://"))
        SigV4Auth(session.get_credentials().get_frozen_credentials(),"bedrock-agentcore",session.region_name).add_auth(req)
        with closing(websocket.create_connection(endpoint,header=dict(req.headers),suppress_origin=True,timeout=20)) as ws:
            counter = 0
            responses = {}
            ready = set()
            def receive():
                msg = json.loads(ws.recv())
                params = msg.get("params",{})
                loader = params.get("loaderId")
                if msg.get("method") == "Network.responseReceived" and params.get("type") == "Document":
                    responses[loader] = params["response"]["status"]
                if msg.get("method") == "Page.lifecycleEvent" and params.get("name") == "DOMContentLoaded":
                    ready.add(loader)
                return msg
            def command(method,params,sid=None):
                nonlocal counter
                counter += 1
                ws.send(json.dumps({"id":counter,"method":method,"params":params,**({"sessionId":sid} if sid else {})}))
                while True:
                    msg = receive()
                    if msg.get("id") == counter:
                        if "error" in msg:
                            raise RuntimeError(msg["error"]["message"])
                        return msg.get("result",{})
            tab = command("Target.createTarget",{"url":"about:blank"})["targetId"]
            sid = command("Target.attachToTarget",{"targetId":tab,"flatten":True})["sessionId"]
            command("Network.enable",{},sid)
            command("Page.enable",{},sid)
            command("Page.setLifecycleEventsEnabled",{"enabled":True},sid)
            nav = command("Page.navigate",{"url":url},sid)
            loader = nav.get("loaderId")
            if nav.get("errorText") or not loader:
                return {"status":"unavailable","url":url,"message":"网页未成功打开。"}
            deadline = monotonic()+18
            while loader not in ready and monotonic() < deadline:
                receive()
            if loader not in ready or responses.get(loader,0) >= 400:
                return {"status":"unavailable","url":url,"message":"网页未就绪或服务器返回了错误。"}
            expr = """(() => {
              const root=document.querySelector('#main-content') || document.querySelector('main') || document.querySelector('article') || document.body;
              return {title:document.title.trim(),url:location.href,links:Array.from(root?.querySelectorAll('a[href]')||[])
                .filter(a=>a.href.startsWith('https://') && a.textContent.trim())
                .slice(0,28).map(a=>({title:a.textContent.trim().slice(0,110),url:a.href.slice(0,1000)})),text:(root?.innerText||'').trim().slice(0,12000)};
            })()"""
            page = command("Runtime.evaluate",{"expression":expr,"returnByValue":True},sid)["result"]["value"]
            public_url(page["url"])
            if not page["text"] or page["title"].strip().lower() in ("just a moment...", "access denied", "robot check"):
                return {"status":"unavailable","url":url,"message":"网页没有提供可引用的正文。"}
            return {"status":"ok",**page}
    finally:
        client.stop_browser_session(browserIdentifier=browser,sessionId=run["sessionId"],**trace_args)


if __name__=="__main__":
    print(json.dumps(browse(sys.argv[1]),ensure_ascii=False))
