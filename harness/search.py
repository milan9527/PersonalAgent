"""Ranked web results from AgentCore, with an official AWS documentation fallback."""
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


def candidates(items, official):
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
        except ValueError:
            continue
        if official and parsed.hostname not in AWS_HOSTS:
            continue
        if not title or not snippet or url in seen:
            continue
        seen.add(url)
        results.append({"title": title[:300], "url": url, "excerpt": snippet[:1000]})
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


def search(query, scope="auto", *, allow_aws_fallback=True):
    query = query.strip()
    if not 1 <= len(query) <= 200 or scope not in ("auto", "web", "aws"):
        raise ValueError("请输入 1 到 200 字的搜索词，并选用有效的来源范围。")
    official = scope == "aws" or (scope == "auto" and re.search(r"(?<![a-z0-9])aws(?![a-z0-9])", query, re.I))
    options = {"filters": {"domainFilter": {"include": list(AWS_HOSTS)}}} if official else {}
    failed = False
    try:
        client = boto3.client("bedrock-agentcore", config=Config(connect_timeout=3, read_timeout=12,
                              retries={"total_max_attempts": 2}))
        items = client.invoke_web_search(webSearchId="web-search.v1", searchQuery=query,
                                         maxResults=6, **options)["results"]
        results = candidates(items, official)
    except (BotoCoreError, ClientError) as exc:
        logging.warning("AgentCore Web Search: %s", getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__))
        failed, results = True, []
    source = "AgentCore Web Search"
    if official and not results and allow_aws_fallback:
        try:
            results = aws_docs(query)
            source = "AWS Knowledge"
        except (OSError, ValueError, KeyError, StopIteration) as exc:
            logging.warning("AWS documentation search: %s", type(exc).__name__)
            failed = True
    if results:
        return {"status": "ok", "source": source, "results": results}
    return {"status": "unavailable" if failed else "no_results", "results": [],
            "message": "未获得可核对的搜索结果。可改写查询，没有可靠依据时请向用户说明。"}


if __name__ == "__main__":
    turn=os.getenv("PERSONAL_ASSISTANT_TURN")
    profile=Path(turn)/"extensions.json" if turn else None
    fallback=not profile or not profile.exists() or "aws___search_documentation" in json.loads(profile.read_text())["tools"]
    print(json.dumps(search(*sys.argv[1:],allow_aws_fallback=fallback), ensure_ascii=False))
