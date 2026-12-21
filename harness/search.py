"""Search AgentCore with the user's terms and an optional alternate name."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import zip_longest
import json
import logging
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

AWS_HOSTS = ("docs.aws.amazon.com", "aws.amazon.com")


def candidates(items, official, domains=()):
    results = []
    seen = set()
    for item in items:
        url = item.get("url") or ""
        title = (item.get("title") or "").strip()
        snippet = (item.get("text") or item.get("context") or "").strip()
        try:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                continue
            hostname = parsed.hostname.rstrip(".").encode("idna").decode().lower()
        except ValueError:
            continue
        if official and hostname not in AWS_HOSTS:
            continue
        if domains and not any(hostname == d or hostname.endswith("." + d) for d in domains):
            continue
        if not title or not snippet or url in seen:
            continue
        seen.add(url)
        hit = {"title": title[:300], "url": url, "excerpt": snippet[:1000]}
        if isinstance(item.get("publishedAt"), datetime):
            hit["publishedAt"] = item["publishedAt"].isoformat()
        results.append(hit)
        if len(results) == 5:
            break
    return results


def aws_docs(query):
    data = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "aws___search_documentation", "arguments": {"search_phrase": query, "limit": 8,
        "topics": ["reference_documentation", "general"]}}}
    req = Request("https://knowledge-mcp.global.api.aws", json.dumps(data).encode(),
                  {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    with urlopen(req, timeout=8) as response:
        raw = response.read(1_000_000).decode()
        if response.headers.get_content_type() == "text/event-stream":
            raw = next(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
    result = json.loads(raw)["result"]
    if result.get("isError"):
        raise ValueError("AWS documentation search error")
    items = []
    for part in result["content"]:
        if part.get("type") == "text":
            items.extend(json.loads(part["text"])["content"]["result"])
    return candidates(items, True)


def source_domains(domains):
    if not isinstance(domains, (tuple, list)) or len(domains) > 5:
        raise ValueError("最多可限定 5 个来源域名。")
    hosts = []
    for value in domains:
        if not isinstance(value, str):
            raise ValueError("请输入域名。")
        host = value.strip().rstrip(".").encode("idna").decode().lower()
        if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*", host):
            raise ValueError("来源范围需要完整域名。")
        if host not in hosts:
            hosts.append(host)
    return hosts


def agentcore_results(queries, official, hosts):
    try:
        client = boto3.client("bedrock-agentcore", config=Config(connect_timeout=3, read_timeout=12,
                              retries={"total_max_attempts": 2}))
    except (BotoCoreError, ClientError) as exc:
        logging.warning("AgentCore Web Search client: %s", type(exc).__name__)
        return [None]
    include = hosts or (list(AWS_HOSTS) if official else [])
    options = {"filters": {"domainFilter": {"include": include}}} if include else {}
    def lookup(term):
        try:
            items = client.invoke_web_search(webSearchId="web-search.v1", searchQuery=term,
                                             maxResults=6, **options)["results"]
            return candidates(items, official, hosts)
        except (BotoCoreError, ClientError) as exc:
            logging.warning("AgentCore Web Search: %s", getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__))
            return None

    if len(queries) == 1:
        return [lookup(queries[0])]
    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(lookup, queries))


def search(query, scope="auto", *, alternate_query="", domains=(), allow_aws_fallback=True):
    query = query.strip()
    if not 1 <= len(query) <= 200 or scope not in ("auto", "web", "aws"):
        raise ValueError("请输入 1 到 200 字的搜索词，并选用有效的来源范围。")
    if not isinstance(alternate_query, str) or len(alternate_query.strip()) > 200:
        raise ValueError("补充搜索词最多 200 字。")
    hosts = source_domains(domains)
    official = scope == "aws" or (scope == "auto" and not hosts and re.search(r"(?<![a-z0-9])aws(?![a-z0-9])", query, re.I))
    if official and hosts and not set(hosts).issubset(AWS_HOSTS):
        raise ValueError("AWS 范围只支持 AWS 官方文档和产品网站，其他域名请选 web。")
    queries = [query]
    alternate = alternate_query.strip()
    if alternate and alternate.casefold() != query.casefold():
        queries.append(alternate)

    pages = agentcore_results(queries, official, hosts)
    failed = None in pages
    results = {}
    for ranks in zip_longest(*(page or [] for page in pages)):
        for item in ranks:
            if item:
                results.setdefault(item["url"].split("#", 1)[0], item)
    source = "AgentCore Web Search"
    if official and not results and allow_aws_fallback:
        try:
            # The official MCP fallback must honor an explicitly narrower domain too.
            for item in aws_docs(alternate or query):
                if not hosts or urlsplit(item["url"]).hostname in hosts:
                    results[item["url"]] = item
            source = "AWS Knowledge"
        except (OSError, ValueError, KeyError, StopIteration) as exc:
            logging.warning("AWS documentation search: %s", type(exc).__name__)
            failed = True
    if results:
        return {"status": "ok", "source": source, "queries": queries, "results": list(results.values())[:5]}
    return {"status": "unavailable" if failed else "no_results", "queries": queries, "results": [],
            "message": "未获得可核对的搜索结果。可改写查询，没有可靠依据时请向用户说明。"}


if __name__ == "__main__":
    turn=os.getenv("PERSONAL_ASSISTANT_TURN")
    profile=Path(turn)/"extensions.json" if turn else None
    fallback=not profile or not profile.exists() or "aws___search_documentation" in json.loads(profile.read_text())["tools"]
    options=json.loads(sys.argv[3]) if len(sys.argv)>3 else {}
    print(json.dumps(search(*sys.argv[1:3],**options,allow_aws_fallback=fallback), ensure_ascii=False))
