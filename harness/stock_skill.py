"""Run named market-data functions from the reviewed, packaged a-stock-data release."""
from __future__ import annotations

import ast
import contextlib
import hashlib
import inspect
import io
import json
import math
import os
import re
import signal
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

GUIDE = Path(__file__).resolve().parent / "skills/a-stock-data/SKILL.md"
GUIDE_SHA256 = "24a445b990cf7aea46399c5f0b0a54c1fbfb157417fe39de3d2249a2b7408d12"
# These guide entries are clients, filesystem operations, or computations on supplied
# DataFrames. Only independently callable market-data interfaces belong in the tool.
SKIP = {"tdx_client", "download_pdf", "apply_adjust", "chip_distribution", "sw_industry_as_of",
        "norm_ticker", "to_joinquant", "forward_pe", "calc_peg", "pe_digestion"}


@lru_cache(maxsize=1)
def packaged_interfaces():
    content = GUIDE.read_bytes()
    if hashlib.sha256(content).hexdigest() != GUIDE_SHA256:
        raise RuntimeError("打包的行情指南版本与执行器不匹配")
    guide = content.decode()
    table = guide.split("## 端点路由速查", 1)[1].split("\n## ", 1)[0]
    routes = {}
    for row in table.splitlines():
        if row.startswith("| ") and "`" in row:
            section, functions, usage, provider = (c.strip() for c in row.strip("|").split("|"))
            for name in re.findall(r"`([a-z]\w*)", functions):
                if name not in SKIP:
                    routes[name] = {"section": section, "usage": usage, "provider": provider}

    # Compile declarations from the immutable guide only. Its runnable examples
    # include network requests, file writes and TLS overrides. Never run them.
    declarations = []
    hosts = set()
    catalog = {}
    for block in re.findall(r"^```python\n(.*?)^```", guide, re.M | re.S):
        if not re.search(r"^def ", block, re.M) or "from mootdx.quotes import" in block:
            continue
        hosts.update(re.findall(r"https?://([a-z0-9.-]+\.[a-z]+)", block))
        for node in ast.parse(block).body:
            if isinstance(node, ast.FunctionDef) and node.name in routes:
                catalog[node.name] = dict(routes[node.name], signature=ast.unparse(node.args))
            if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef)):
                declarations.append(node)
            elif isinstance(node, ast.Assign) and all(isinstance(t, ast.Name) and
                    (t.id.isupper() or t.id.startswith("_")) for t in node.targets):
                declarations.append(node)
            elif isinstance(node, ast.Try) and "from requests.adapters import HTTPAdapter" in ast.unparse(node):
                declarations.append(node)
            elif isinstance(node, ast.Expr) and ast.unparse(node).startswith("EM_SESSION.headers.update("):
                declarations.append(node)
    if catalog.keys() != routes.keys():
        raise RuntimeError("行情路由表与函数声明不匹配：" + str(routes.keys() - catalog.keys()))
    program = compile(ast.Module(body=declarations, type_ignores=[]), str(GUIDE), "exec",
                      dont_inherit=False)
    return catalog, program, hosts


def validate(params, fn):
    if not isinstance(params, dict):
        raise ValueError("params 必须是接口参数对象")
    try:
        inspect.signature(fn).bind(**params)
    except TypeError as exc:
        raise ValueError(f"请按签名填写参数：{fn.__name__}{inspect.signature(fn)} ({exc})") from None
    for key, value in params.items():
        if value is None or type(value) is bool:
            continue
        if key in ("codes", "symbols") and isinstance(value, list):
            if 1 <= len(value) <= 40 and all(isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9.]{1,16}", v) for v in value):
                continue
        if type(value) in (int, float) and math.isfinite(value) and abs(value) <= 10**12:
            if key in ("count", "limit", "num", "days", "top", "top_n", "page_size", "max_pages",
                       "page_no", "page_num", "page", "size", "forward_days", "look_back"):
                if type(value) is not int or not 1 <= value <= (10 if key == "max_pages" else 5000):
                    raise ValueError(f"无效的条数或页数：{key}")
            continue
        if isinstance(value, str) and len(value) <= 160 and re.fullmatch(r"[\w .,+*()%\-]*", value):
            continue
        raise ValueError(f"无效的接口参数：{key}")


def catalog_entries(catalog):
    return [{"endpoint": name, **info} for name, info in catalog.items()]


def page(value, offset, count, within_record=False):
    """Page result sets, preserving the fields of each returned record."""
    import pandas as pd
    if isinstance(value, pd.DataFrame):
        if value.index.name and value.index.name not in value.columns:
            value = value.reset_index()
        return json.loads(value.iloc[offset:offset+count].to_json(orient="records", date_format="iso", force_ascii=False))
    if isinstance(value, pd.Series):
        value = value.to_dict()
    if isinstance(value, dict):
        return {str(k): page(v, offset, count, within_record) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        rows = value if within_record else value[offset:offset+count]
        return [page(v, 0, count, True) for v in rows]
    if isinstance(value, str):
        return value[:2500]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def data_result(value, offset, count):
    length = len(value) if hasattr(value, "__len__") and not isinstance(value, (str, dict)) else None
    data = page(value, offset, count)
    while count > 1 and len(json.dumps(data, ensure_ascii=False, default=str).encode()) > 42000:
        count = max(1, count // 2)
        data = page(value, offset, count)
    if len(json.dumps(data, ensure_ascii=False, default=str).encode()) > 64000:
        raise ValueError("单条结果过大，请缩小接口的查询范围")
    present = bool(data)
    if isinstance(data, dict):
        for field in ("total", "items", "rows", "boards"):
            if field in data and not data[field]:
                present = False
    return {"status": "ok" if present else "no_results", "data": data,
            **({"total": length, "next_offset": offset + count if offset + count < length else None}
               if length is not None else {})}


def run(args):
    catalog, program, hosts = packaged_interfaces()
    endpoint = args.get("endpoint")
    if not endpoint:
        return {"status": "ok", "message": "目录只描述能力。需要实际数据时，用 query 调用匹配的 endpoint 和 params。",
                "interfaces": catalog_entries(catalog)}
    if endpoint not in catalog:
        raise ValueError("未知取数接口，请先用 catalog 查看可执行的接口")
    params = args.get("params", {})
    count, offset = args.get("count", 10), args.get("offset", 0)
    if type(count) is not int or not 1 <= count <= 120 or type(offset) is not int or not 0 <= offset <= 100000:
        raise ValueError("count 应为 1–120，offset 应为非负整数且不超过 100000")
    if endpoint.startswith("iwencai_") and not os.getenv("IWENCAI_API_KEY"):
        return {"status": "unavailable", "endpoint": endpoint, "message": "此上游接口需要配置 iwencai API Key"}

    import requests
    urls = {}
    def allow_connections(event, args):
        if event == "http.client.connect" and (args[1].lower() not in hosts or args[2] not in (80, 443)):
            raise ValueError("此地址不在打包技能的数据源中")
    sys.addaudithook(allow_connections)
    def remember(url):
        parts = urlsplit(url)
        if parts.hostname in hosts and len(urls) < 6:
            query = [(k, v) for k, v in parse_qsl(parts.query)
                     if not re.search("token|sign|key|secret|callback|^ut$", k, re.I)]
            clean = parts._replace(query=urlencode(query) if not endpoint.startswith("iwencai_") else "", fragment="").geturl()
            urls[clean] = {"url": clean, "title": catalog[endpoint]["provider"] + " · " + endpoint}

    send = requests.Session.send
    def send_request(session, request, **kwargs):
        response = send(session, request, **kwargs)
        if response.ok:
            remember(response.url)
        return response
    urlopen = urllib.request.urlopen
    def open_request(*args, **kwargs):
        response = urlopen(*args, **kwargs)
        remember(response.geturl())
        return response

    namespace = {"__name__": "stock_upstream"}
    # A fresh worker runs exactly one query. No mutable account guide, model
    # program, caller-supplied path or URL is accepted as executable input.
    requests.Session.send = send_request
    urllib.request.urlopen = open_request
    with contextlib.redirect_stdout(io.StringIO()):
        exec(program, namespace)
        fn = namespace[endpoint]
        validate(params, fn)
        data = fn(**params)
        result = data_result(data, offset, count)
    if endpoint == "dividend_history":
        # RPT_SHAREBONUS_DET's IMPL_PLAN_PROFILE expresses PRETAX_BONUS_RMB per ten shares.
        result["units"] = {"bonus_rmb": "元/10股，税前", "transfer_ratio": "每10股转增股数", "bonus_ratio": "每10股送股数"}
    if not urls and endpoint.startswith("baostock_") and result["status"] == "ok":
        urls["baostock"] = {"url": "https://www.baostock.com/", "title": "BaoStock · " + endpoint}
    return {**result, "endpoint": endpoint, "provider": catalog[endpoint]["provider"],
            "retrieved_at": datetime.now(timezone.utc).isoformat(), "sources": list(urls.values()) if result["status"] == "ok" else []}


if __name__ == "__main__":
    def timed_out(*_):
        raise TimeoutError("上游取数超时")
    signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(50)
    try:
        with tempfile.TemporaryDirectory() as scratch:
            os.chdir(scratch)
            os.environ["HOME"] = scratch
            result = run(json.loads(sys.argv[1]))
    except (ValueError, TypeError) as exc:
        result = {"status": "error", "message": str(exc)[:250]}
    except Exception as exc:
        result = {"status": "unavailable", "message": "上游接口未能返回可核实的数据", "error": type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False, default=str, allow_nan=False))
