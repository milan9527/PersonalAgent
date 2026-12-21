"""Read pinned skills and call the assistant's managed tools."""
import json
import math
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
SKILLS = ROOT / "skills"
AWS_TOOLS = {t["name"] for t in json.loads((ROOT / "aws-mcp-tools.json").read_text())}
MCP = "https://aws-mcp.us-east-1.api.aws/mcp"


def read_skill(name, file="SKILL.md", offset=0, heading=None):
    if name not in {s["name"] for s in json.loads((SKILLS / "catalog.json").read_text())}:
        raise ValueError("自定义扩展目录中没有该技能")
    directory = SKILLS / name
    files = sorted(str(p.relative_to(directory)) for p in directory.rglob("*") if p.is_file())
    if file not in files:
        raise ValueError("请选择技能内的文件")
    content = (directory / file).read_text()
    turn = os.getenv("PERSONAL_ASSISTANT_TURN")
    if turn and (Path(turn)/"extensions.json").exists():
        profile = json.loads((Path(turn)/"extensions.json").read_text())["skills"]
        if name not in profile:
            raise ValueError("此账号未启用该技能。")
        if file=="SKILL.md" and "content" in profile[name]:
            content = profile[name]["content"]
    if heading:
        matches = list(re.finditer(r"^#{1,6} .+$", content, re.M))
        position = next((m.start() for m in matches if heading.casefold() in m[0].casefold()), None)
        if position is None:
            return {"status": "no_match", "headings": [m[0] for m in matches if len(m[0]) < 130][:180]}
        offset = position
    if type(offset) is not int or not 0 <= offset <= len(content):
        raise ValueError("无效的字符偏移")
    end = min(offset + 6500, len(content))
    return {"status":"ok", "skill":name, "file":file, "files":files, "offset":offset,
            "next_offset":end if end < len(content) else None, "text":content[offset:end]}


def aws_agentic(action, topic="overview"):
    """Activate the requested AgentCore guide or inspect this application's resources."""
    if action == "guide":
        file = "SKILL.md" if topic == "overview" else f"services/{topic}/README.md"
        if topic != "overview" and topic not in {p.parent.name for p in (SKILLS/"aws-agentic-ai"/"services").glob("*/README.md")}:
            raise ValueError("请选择目录中的 AgentCore 服务")
        return read_skill("aws-agentic-ai",file=file)
    if action != "status":
        raise ValueError("请选择 guide 或 status")
    import boto3
    from botocore.config import Config
    control = boto3.client("bedrock-agentcore-control",config=Config(connect_timeout=3,read_timeout=8,retries={"total_max_attempts":2}))
    endpoint = control.get_agent_runtime_endpoint(agentRuntimeId=os.environ["PERSONAL_RUNTIME_ID"],endpointName="DEFAULT")
    memory = control.get_memory(memoryId=os.environ["MEMORY_ID"])["memory"]
    return {"status":"ok","skill":"aws-agentic-ai","source":"AWS AgentCore control plane",
            "region":control.meta.region_name,"checked_at":datetime.now(timezone.utc).isoformat(),
            "runtime":{"endpoint":endpoint["name"],"status":endpoint["status"],"live_version":endpoint["liveVersion"]},
            "memory":{"status":memory["status"],"event_expiry_days":memory["eventExpiryDuration"]}}


def fetch(url):
    with urlopen(Request(url, headers={"User-Agent":"PersonalAssistant/1.0"}), timeout=12) as response:
        return response.read(1_000_000)


def number(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("行情数据缺失")
    return value


def stock_screen(kind, count=10):
    if type(count) is not int or not 1 <= count <= 120:
        raise ValueError("请选取 1 至 120 条记录")
    now = datetime.now(timezone(timedelta(hours=8)))
    if kind == "themes":
        source = f"https://zx.10jqka.com.cn/event/api/getharden/date/{now.date()}/orderby/date/orderway/desc/charset/GBK/"
    elif kind == "popular":
        source = "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock?stock_type=a&type=hour&list_type=normal"
    else:
        raise ValueError("未知的热点数据集")
    raw = fetch(source)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gb18030")
    data = json.loads(text)
    status = data.get("errocode" if kind == "themes" else "status_code")
    if str(status) != "0":
        raise ValueError("同花顺未返回成功的数据响应")
    result = {"source":source, "retrieved_at":now.isoformat(timespec="seconds")}
    if kind == "themes":
        rows = data["data"]
        result["trade_date"] = data.get("date")
        result["title"] = "同花顺 · 强势股题材归因"
    else:
        rows = data["data"]["stock_list"]
        result.update(title="同花顺 · A 股小时人气榜", period="hour")
    if not isinstance(rows, list):
        raise ValueError("热点数据格式不符")
    stocks = []
    tags = Counter()
    for row in rows:
        code = str(row.get("code", ""))
        if not re.fullmatch(r"[0-9]{6}", code) or not row.get("name"):
            continue
        stock = {"code":code, "name":row["name"]}
        if code.startswith(("0","3","6","4","8","92")):
            exchange = "sh" if code.startswith("6") else "sz" if code.startswith(("0","3")) else "bj"
            stock["symbol"] = exchange + code
        if kind == "themes":
            if not result["trade_date"] or row.get("date") != result["trade_date"] or not row.get("reason"):
                continue
            stock["reason"] = row["reason"]
            tags.update(list(dict.fromkeys(s.strip() for s in row["reason"].split("+") if s.strip())))
        else:
            stock.update(rank=int(row["order"]), change_pct=row.get("rise_and_fall"),
                         rank_change=row.get("hot_rank_chg"), concepts=(row.get("tag") or {}).get("concept_tag") or [])
        stocks.append(stock)
    if kind == "popular":
        stocks.sort(key=lambda item:item["rank"])
    else:
        result["theme_counts"] = dict(tags.most_common(count))
    return {**result, "status":"ok" if stocks else "no_results", "total":len(stocks), "stocks":stocks[:count]}


def stock(tool, symbol, period="day", count=10):
    symbol = symbol.lower()
    if not re.fullmatch(r"(?:sh|sz|bj)[0-9]{6}", symbol):
        raise ValueError("请用带交易所前缀的代码，例如 sh600519")
    source = "https://gu.qq.com/" + symbol
    if tool == "a_stock_quote":
        fields = fetch("https://qt.gtimg.cn/q=" + symbol).decode("gbk").strip().split('"')
        parts = fields[1].split("~") if len(fields) > 1 else []
        if fields[0].strip() != f"v_{symbol}=" or len(parts) < 35 or parts[2] != symbol[2:]:
            raise ValueError("行情源没有该证券的数据")
        stamp = datetime.strptime(parts[30], "%Y%m%d%H%M%S").isoformat() + "+08:00"
        return {"status":"ok", "symbol":symbol, "name":parts[1], "as_of":stamp, "source":source,
                "price":number(parts[3]), "previous_close":number(parts[4]), "change_pct":number(parts[32])}
    if symbol.startswith("bj") or period not in ("day","week","month") or type(count) is not int or not 1 <= count <= 120:
        raise ValueError("K 线支持沪深证券、day/week/month 及最近 1 至 120 根")
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},{period},,,{count},qfq"
    node = json.loads(fetch(url))["data"].get(symbol, {})
    data = node.get("qfq" + period, node.get(period))
    if not data:
        raise ValueError("行情源未提供所选周期的数据")
    rows = []
    for row in data[-count:]:
        date = datetime.strptime(row[0], "%Y-%m-%d").date().isoformat()
        rows.append([date, *[number(x) for x in row[1:6]]])
        if len(rows[-1]) != 6 or len(rows)>1 and rows[-2][0] >= date:
            raise ValueError("K 线记录无效")
    return {"status":"ok", "symbol":symbol, "source":source, "period":period, "adjust":"前复权",
            "volume_unit":"股" if symbol.startswith(("sh688","sh689")) else "手",
            "columns":["日期","开盘","收盘","最高","最低","成交量"], "rows":rows}


def mcp_request(method, params, session=None, *, endpoint=MCP, service="aws-mcp", region="us-east-1"):
    import boto3
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    message = {"jsonrpc":"2.0","method":method,"params":params}
    if not method.startswith("notifications/"):
        message["id"] = 1
    payload = json.dumps(message).encode()
    headers = {"Content-Type":"application/json", "Accept":"application/json, text/event-stream"}
    if session:
        headers.update({"Mcp-Session-Id":session, "Mcp-Protocol-Version":"2025-03-26"})
    req = AWSRequest(method="POST", url=endpoint, data=payload, headers=headers)
    SigV4Auth(boto3.Session().get_credentials().get_frozen_credentials(), service,region).add_auth(req)
    with urlopen(Request(endpoint, payload, dict(req.headers)), timeout=16) as response:
        raw = response.read(2_000_000).decode()
        if raw and response.headers.get_content_type() == "text/event-stream":
            raw = next(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
        return json.loads(raw) if raw else {}, response.headers.get("Mcp-Session-Id")


def aws_mcp(tool, arguments):
    if tool not in AWS_TOOLS:
        raise ValueError("未知 AWS MCP 工具")
    init, session = mcp_request("initialize", {"protocolVersion":"2025-03-26","capabilities":{},
                                "clientInfo":{"name":"personal-assistant","version":"1"}})
    if not session or "result" not in init:
        raise RuntimeError("AWS MCP 初始化失败")
    mcp_request("notifications/initialized", {}, session)
    rpc, _ = mcp_request("tools/call", {"name":tool,"arguments":arguments}, session)
    result = rpc.get("result", {})
    parts = [p["text"] for p in result.get("content", []) if p.get("type") == "text"]
    if not parts or rpc.get("error") or result.get("isError"):
        return {"status":"unavailable", "message":"AWS MCP 未能完成此请求。", "detail":"\n".join(parts)[:700]}
    output = "\n".join(parts)
    sources = []
    if tool == "aws___read_documentation":
        for part in parts:
            for doc in json.loads(part).get("content",{}).get("result",[]):
                if doc.get("status") == "SUCCESS" and doc.get("url","").startswith("https://"):
                    sources.append({"url":doc["url"],"title":doc.get("title") or doc["url"].split("/")[-1]})
    return {"status":"ok","provider":"AWS MCP Server","sources":sources,"content":output[:15000],"truncated":len(output)>15000}


def search_knowledge(query):
    import boto3
    if not isinstance(query,str) or not 0 < len(query.strip()) <= 1000:
        raise ValueError("请输入 1 到 1000 字的知识库问题。")
    params={"endpoint":os.environ["KNOWLEDGE_GATEWAY_URL"],"service":"bedrock-agentcore",
            "region":boto3.Session().region_name}
    init, session=mcp_request("initialize",{"protocolVersion":"2025-03-26","clientInfo":{"name":"personal-assistant","version":"1"},"capabilities":{}},**params)
    if "result" not in init:
        raise RuntimeError("AgentCore Gateway 初始化失败。")
    if session:
        mcp_request("notifications/initialized",{},session,**params)
    rpc,_=mcp_request("tools/call",{"name":"managed-kb___Retrieve",
        "arguments":{"retrievalQuery":{"text":query.strip()}}},session,**params)
    result=rpc.get("result",{})
    if rpc.get("error") or result.get("isError"):
        raise RuntimeError("AgentCore Gateway 知识库检索失败。")
    hits=[]
    for part in result.get("content",[]):
        if part.get("type")!="text":
            continue
        for hit in json.loads(part["text"]).get("retrievalResults",[]):
            text=hit.get("content",{}).get("text")
            if text:
                source=hit.get("location",{}).get("s3Location",{}).get("uri","")
                hits.append({"text":text[:4000], "source":source.rsplit("/",1)[-1]})
    return {"status":"ok" if hits else "no_results","provider":"AgentCore Gateway · Bedrock Managed Knowledge Base","results":hits[:6]}


def interpret(code, language="python"):
    import boto3
    from botocore.config import Config
    if language not in ("python", "javascript", "typescript") or not 0 < len(code.strip()) <= 16000:
        raise ValueError("代码或语言无效")
    client = boto3.client("bedrock-agentcore", config=Config(connect_timeout=3,read_timeout=36,retries={"total_max_attempts":1}))
    tool = {"codeInterpreterIdentifier":os.environ.get("CODE_INTERPRETER_ID","aws.codeinterpreter.v1")}
    if os.getenv("PERSONAL_TRACE_PARENT"):
        tool["traceParent"] = os.environ["PERSONAL_TRACE_PARENT"]
    run = client.start_code_interpreter_session(**tool, sessionTimeoutSeconds=120)
    session = {**tool, "sessionId":run["sessionId"]}
    try:
        stream = client.invoke_code_interpreter(**session, name="executeCode", arguments={"language":language,"code":code})["stream"]
        try:
            for event in stream:
                if "result" not in event:
                    raise RuntimeError("Code Interpreter 流返回错误")
                result = event["result"]
                content = "\n".join(p["text"] for p in result.get("content",[]) if p.get("text"))
                return {"status":"error" if result.get("isError") else "ok", "language":language,
                        "output":content[:15000],"truncated":len(content)>15000}
        finally:
            stream.close()
        raise RuntimeError("Code Interpreter 没有返回执行结果")
    finally:
        client.stop_code_interpreter_session(**session)


def dispatch(tool, args):
    if tool.startswith("mcp_"):
        from harness import mcp_connections
        turn = Path(os.environ["PERSONAL_ASSISTANT_TURN"])
        profile = json.loads((turn/"extensions.json").read_text())
        descriptor = profile["tools"].get(tool,{}).get("mcp")
        if not descriptor:
            raise ValueError("此轮未授权 MCP 工具。")
        folder = Path(os.environ["PERSONAL_MCP_ACCOUNT"])
        return mcp_connections.call(folder,descriptor,args)
    if tool == "code_interpreter" and "url" in args:
        if "code" in args or not os.getenv("CODE_INTERPRETER_ID"):
            raise ValueError("请使用已联网的解释器并单独提供网址。")
        from harness.web import interpreter_page
        return interpreter_page(args["url"])
    if tool=="search_knowledge_base":return search_knowledge(**args)
    memory_ops={"save_memory":"save","recall_memories":"search","update_memory":"update","forget_memory":"delete"}
    if tool in memory_ops:
        from harness import personal
        if not os.getenv("MEMORY_ID"):raise ValueError("本环境未配置长期记忆。")
        if tool=="save_memory" and os.getenv("PERSONAL_CONVERSATION_ID"):
            args={**args,"sourceSession":os.environ["PERSONAL_CONVERSATION_ID"]}
        return personal.memory("memory."+memory_ops[tool],os.environ["PERSONAL_ACTOR_ID"],os.environ["MEMORY_ID"],args,origin="chat")
    if tool in ("list_documents","search_documents","read_document","create_office_file"):
        from harness import documents
        folder=Path(os.environ["PERSONAL_DOCUMENT_DIR"])
        if tool=="create_office_file":return documents.create_office(folder,args["title"],args["format"],args["data"])
        if tool=="list_documents":return {"documents":documents.listing(folder)}
        if tool=="search_documents":return {"documents":documents.search(folder,args["query"])}
        doc=documents.read(folder,args["id"])
        offset=args.get("offset",0)
        if type(offset)!=int or offset<0:raise ValueError("正文位置无效。")
        content=doc.get("content","")
        stop=offset+16000
        return {"id":doc["id"],"title":doc["title"],"content":content[offset:stop],"next_offset":stop if stop<len(content) else None,
                "note":doc.get("note",""),"status":"ok" if content.strip() else "no_text"}
    if tool in AWS_TOOLS:
        return aws_mcp(tool, args)
    if tool in ("a_stock_quote", "a_stock_kline"):
        return stock(tool, **args)
    if tool == "a_stock_screen":
        return stock_screen(**args)
    return {"read_skill":read_skill, "code_interpreter":interpret, "aws_agentic":aws_agentic}[tool](**args)


if __name__ == "__main__":
    try:
        output = dispatch(sys.argv[1], json.loads(sys.argv[2]))
    except ValueError as exc:
        output = {"status":"error","message":str(exc)[:250]}
    except Exception as exc:
        output = {"status":"unavailable","message":"工具服务未完成请求","error":getattr(exc,"response",{}).get("Error",{}).get("Code",type(exc).__name__)}
    print(json.dumps(output,ensure_ascii=False))
