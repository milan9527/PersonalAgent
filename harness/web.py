"""Read public pages for Harness Web Fetch and render interactive pages with AgentCore Browser."""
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


def fetch_public(url):
    """Return a bounded response for the native Harness web_fetch renderer."""
    import html
    import re
    import ssl
    from urllib.parse import urljoin
    import urllib3

    try:
        for _ in range(6):
            target = urlparse(url)
            if (len(url)>4096 or target.scheme != "https" or not target.hostname or target.username is not None
                    or target.password is not None or target.port not in (None,443)):
                return {"status":"invalid","message":"需要公开 HTTPS 网址。"}
            host = target.hostname.encode("idna").decode()
            addresses = [ipaddress.ip_address(row[4][0]) for row in socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)]
            if not addresses or not all(a.is_global and not a.is_multicast and not a.is_reserved for a in addresses):
                return {"status":"invalid","message":"需要公开 HTTPS 网址。"}
            address = min(addresses,key=lambda a:a.version)
            pool = urllib3.HTTPSConnectionPool(str(address),port=443,server_hostname=host,assert_hostname=host,
                                              ssl_context=ssl.create_default_context())
            try:
                path = target._replace(scheme="",netloc="",path=target.path or "/",fragment="").geturl()
                response = pool.urlopen("GET",path,headers={"Host":target.netloc,"User-Agent":"PersonalAgent/1.0",
                    "Accept-Encoding":"identity"},redirect=False,retries=False,preload_content=False,
                    timeout=urllib3.Timeout(connect=4,read=7))
                try:
                    status = response.status
                    if status in (301,302,303,307,308) and response.headers.get("Location"):
                        url = urljoin(url,response.headers["Location"])
                        continue
                    mime = response.headers.get("Content-Type","").lower()
                    kind = "html" if "text/html" in mime or "xhtml+xml" in mime else "text"
                    if kind=="text" and not (mime.startswith("text/") or "json" in mime or "xml" in mime):
                        return {"status":"unavailable","message":"该网页未返回可读取的文本。"}
                    raw = response.read(360001,decode_content=False)
                    charset = re.search(r'charset=["\']?([\w.-]+)',mime)
                    content = raw[:360000].decode(charset[1] if charset else "utf-8","replace")
                    title = re.search(r"<title[^>]*>(.*?)</title>",content,re.I|re.S)
                    page_title = html.unescape(title[1]).strip()[:240] if title else ""
                    needs_render = False
                    if kind=="html" and content.strip():
                        from lxml import html as dom, etree
                        try:
                            document = dom.fromstring(content,parser=dom.HTMLParser(no_network=True))
                            has_script = any(
                                el.get("type","").lower().strip() in ("","module","text/javascript","application/javascript","text/ecmascript","application/ecmascript")
                                for el in document.xpath("//script[@src or normalize-space()]")
                            )
                            for el in document.xpath("//script|//style|//svg|//template|//noscript|//*[@hidden]"):
                                el.drop_tree()
                            roots = document.xpath("//main") or document.xpath("//article") or document.xpath("//body")
                            root = roots[0] if roots else document
                            for el in root.iter():
                                for attr in list(el.attrib):
                                    if attr not in ("href","alt","colspan","rowspan"): del el.attrib[attr]
                                if el.get("href"): el.set("href",urljoin(url,el.get("href")))
                            visible = " ".join(root.text_content().split())
                            needs_render = (not visible and has_script) or (len(visible)<300 and bool(re.search(
                                r"enable javascript|javascript (?:is required|must be enabled)|^loading[. …]*$|正在加载|请启用.{0,3}javascript",
                                visible,re.I)))
                            content = dom.tostring(root,encoding="unicode")
                            if page_title:
                                content = "<p>页面标题："+html.escape(page_title)+"</p>"+content
                        except (ValueError,etree.ParserError):
                            pass
                    outcome = "ok" if 200<=status<300 else "restricted" if status in (401,403,429) else "unavailable"
                    return {"status":outcome,"statusCode":status,"url":url,"title":page_title or url,"needsRender":needs_render,
                            "body":{"kind":kind,"content":content},"truncated":len(raw)>360000}
                finally:
                    response.close()
            finally:
                pool.close()
        return {"status":"unavailable","message":"网页重定向过多。"}
    except (OSError,ValueError,LookupError,urllib3.exceptions.HTTPError):
        return {"status":"unavailable","message":"无法获取公开网页正文。"}


if __name__=="__main__":
    print(json.dumps(fetch_public(sys.argv[2]) if sys.argv[1]=="--fetch" else browse(sys.argv[1]),ensure_ascii=False))
