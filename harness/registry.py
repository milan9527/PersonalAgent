"""Account-specific extensions share the same EFS workspace across Runtime sessions."""
import fcntl
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CATALOG = json.loads((ROOT/"capabilities.json").read_text())
ITEMS = {row["name"]:(kind,row) for kind,rows in CATALOG.items() for row in rows}
CORE = {"read_webpage":"Browser", "code_interpreter":"Code Interpreter", "search_web":"Web Search",
        "search_knowledge_base":"Knowledge Base"}
BUILTINS = {**CORE, "web_fetch":"DeepSeek Harness Web Fetch"}
BASIC = {
    "web_fetch":"DeepSeek Harness Web Fetch",
    "list_documents":"列出文件", "search_documents":"搜索文件", "read_document":"阅读文件",
    "save_document":"保存文档", "create_office_file":"生成 Office 文档", "create_artifact":"制作交互作品",
    "save_memory":"保存记忆", "recall_memories":"检索记忆", "update_memory":"更正记忆", "forget_memory":"删除记忆",
}


def config(folder, filename="extensions.json"):
    path = folder / filename
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        # A warm EFS client can cache a missing filename after another VM creates it.
        # Publish a complete empty object on first use and never replace another writer's file.
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=folder) as seed:
            seed.write(b"{}")
            seed.flush()
            os.fsync(seed.fileno())
            try:
                os.link(seed.name, path)
            except FileExistsError:
                pass
        return json.loads(path.read_text())


def entry(name, changes):
    if name in BUILTINS:
        return {"installed":True, "enabled":changes.get(name,{}).get("enabled",True)}
    default = name in BASIC
    if name in ("a_stock_quote", "a_stock_kline"):
        skill = changes.get("a-stock-data", {})
        default = skill.get("installed", False) and skill.get("enabled", False)
    state = {"installed":default, "enabled":default}
    state.update(changes.get(name,{}))
    return state


def snapshot(folder, *, for_subagent=False):
    from harness import mcp_connections
    changes = config(folder)
    enabled = {"skills":{}, "tools":{}}
    for name,(kind,_) in ITEMS.items():
        item = entry(name,changes)
        # Built-ins are always installed. Each sub-agent has its own grant list.
        if item["installed"] and (item["enabled"] or (for_subagent and name in BUILTINS)):
            enabled[kind][name] = {k:v for k,v in item.items() if k not in ("installed","enabled")}
            if name in CORE:
                enabled[kind][name]["builtin"] = CORE[name]
            elif name in BASIC:
                enabled[kind][name]["basic"] = BASIC[name]
    enabled["tools"].update(mcp_connections.snapshot(folder))
    return enabled


def listing(changes):
    rows = []
    for name,(kind,base) in ITEMS.items():
        row = {**base,**entry(name,changes)}
        row.pop("content",None)
        row["kind"] = "skill" if kind=="skills" else "tool"
        row["builtin"] = BUILTINS.get(name,"")
        row["basic"] = BASIC.get(name,"")
        row["origin"] = "harness" if name=="web_fetch" else "agentcore" if name in CORE else "custom"
        rows.append(row)
    return {"items":rows}


def validate(value, scheme):
    kinds = {"string":str,"integer":int,"number":(float,int),"boolean":bool,"array":list,"object":dict}
    kind = scheme.get("type")
    if kind in kinds and (not isinstance(value,kinds[kind]) or type(value) is bool and kind!="boolean"):
        raise ValueError("默认参数的类型不正确。")
    if "enum" in scheme and value not in scheme["enum"]:
        raise ValueError("默认参数超出允许的选项。")
    if kind in ("integer","number") and (value<scheme.get("minimum",value) or value>scheme.get("maximum",value)):
        raise ValueError("默认数值超出允许范围。")
    if kind=="array" and "items" in scheme:
        for item in value:
            validate(item,scheme["items"])
    if kind=="object":
        for key,item in value.items():
            props=scheme.get("properties",{})
            if key not in props and scheme.get("additionalProperties") is False:
                raise ValueError("对象参数包含未知字段。")
            validate(item,props.get(key,{}))
        if any(key not in value for key in scheme.get("required",[])):
            raise ValueError("对象参数缺少必填字段。")


def manage(folder,action,body):
    if action=="extensions.list":
        return listing(config(folder))
    name = body.get("id")
    if name not in ITEMS:
        raise ValueError("未找到扩展。")
    kind,base = ITEMS[name]
    if action=="extensions.detail":
        item=entry(name,config(folder))
        if kind=="skills" and item["installed"]:
            return {"content":item.get("content") if "content" in item else (ROOT/"skills"/name/"SKILL.md").read_text()}
        return {}
    if action!="extensions.change":
        raise ValueError("未知的扩展操作。")
    op = body.get("op")
    if name in BUILTINS and op not in ("enable","disable"):
        raise ValueError("内置工具支持启用和停用。")
    folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (folder/".extensions.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        changes=config(folder)
        item=entry(name,changes)
        if op=="install":
            if not item["installed"]:
                item={"installed":True,"enabled":True}
        elif op=="uninstall":
            item={"installed":False,"enabled":False}
        elif not item["installed"]:
            raise ValueError("请先安装扩展。")
        elif op in ("enable","disable"):
            item["enabled"]=op=="enable"
        elif op=="reset":
            item={"installed":True,"enabled":item["enabled"]}
        elif op=="edit":
            desc=body.get("description")
            if not isinstance(desc,str) or not 0<len(desc.strip())<=2000:
                raise ValueError("描述须为 1 至 2000 字。")
            item["description"]=desc.strip()
            if kind=="skills":
                content=body.get("content")
                if not isinstance(content,str) or not content.strip() or len(content.encode())>620000:
                    raise ValueError("技能正文须在 620 KB 以内。")
                item["content"]=content
            else:
                defaults=body.get("defaults",{})
                props=base["parameters"]["properties"]
                if not isinstance(defaults,dict) or defaults.keys()-props.keys() or len(json.dumps(defaults))>10000:
                    raise ValueError("请使用参数列表中的名称，默认值合计最多 10 KB。")
                for field,value in defaults.items():
                    validate(value,props[field])
                item["defaults"]=defaults
        else:
            raise ValueError("未知的扩展操作。")
        changes[name]=item
        tmp=folder/".extensions.tmp"
        tmp.write_text(json.dumps(changes,ensure_ascii=False))
        os.replace(tmp,folder/"extensions.json")
        return listing(changes)
