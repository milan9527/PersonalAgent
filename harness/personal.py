"""Per-account files and semantic memories. Actor IDs are assigned by the ECS API."""
import fcntl
import hashlib
import json
import os
import time
from contextlib import contextmanager
import uuid
from datetime import datetime, timezone
from pathlib import Path
import boto3


def notes_dir(root, actor):
    result=root / actor / "documents"
    result.mkdir(mode=0o700, parents=True, exist_ok=True)
    return result


@contextmanager
def memory_journal(actor):
    # AgentCore's list and semantic indexes can lag successful writes.
    root=Path(os.environ.get("PERSONAL_ASSISTANT_HOME", ".assistant")) / str(uuid.UUID(actor)) / ".memory-writes"
    root.mkdir(parents=True,mode=0o700,exist_ok=True)
    with (root/"lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        recent={}
        for path in root.glob("*.json"):
            if time.time()-path.stat().st_mtime>86400:
                path.unlink()
                continue
            row=json.loads(path.read_text())
            recent[row["id"]]=row
        yield root,recent


CATEGORIES=("preferences","facts","episodes")


def record_view(record, category="preferences"):
    stamp=record.get("timestamp") or record.get("createdAt")
    origin=record.get("metadata",{}).get("origin",{}).get("stringValue")
    text=record["content"]["text"]
    topics=[]
    try:
        obj=json.loads(text)
        if category=="preferences" and isinstance(obj,dict) and isinstance(obj.get("preference"),str):
            text=obj["preference"]
            topics=[t for t in obj.get("categories",[]) if isinstance(t,str)] if isinstance(obj.get("categories"),list) else []
    except (ValueError,TypeError):pass
    if category=="episodes" and text.lstrip().startswith("<"):
        from defusedxml.ElementTree import fromstring
        try:
            node=fromstring("<entry>"+text+"</entry>")
            text="\n".join(part.strip() for part in node.itertext() if part.strip())
        except ValueError:pass
        except SyntaxError:pass
    metadata=record.get("metadata",{})
    source=metadata.get("sourceSession",{}).get("stringValue")
    return {"category":category,"topics":topics,**({"sourceSession":source} if source else {}),"id":record["memoryRecordId"],"text":text,
            "updated":stamp.isoformat() if stamp else "",
            "origin":origin or ("auto" if record.get("memoryStrategyId") else "manual")}


def memory(action, actor, memory_id, body, origin="manual"):
    c=boto3.client("bedrock-agentcore")
    base=f"/users/{uuid.UUID(actor)}/"
    category=body.get("category","preferences")
    if category not in CATEGORIES:raise ValueError("未知的记忆类别。")
    namespace=base+category+"/"
    scope={"memoryId":memory_id,"namespace":namespace}
    with memory_journal(actor) as (root,recent):
        if action in ("memory.list","memory.search"):
            if action=="memory.search":
                response=c.retrieve_memory_records(memoryId=memory_id,namespacePath=base,searchCriteria={"searchQuery":body["prompt"][:2000],"topK":12})
                remote=response["memoryRecordSummaries"]
            else:
                remote=[]
                token={}
                while True:
                    response=c.list_memory_records(memoryId=memory_id,namespacePath=base,**token)
                    remote.extend(response["memoryRecordSummaries"])
                    if not response.get("nextToken"):break
                    token={"nextToken":response["nextToken"]}
            rows={}
            for r in remote:
                kind=next((k for k in CATEGORIES if base+k+"/" in r.get("namespaces",[])),"preferences")
                rows[r["memoryRecordId"]]=record_view(r,kind)
            for key,row in recent.items():
                if row.get("deleted"):rows.pop(key,None)
                elif key in rows or action=="memory.list":rows[key]=row
            if action=="memory.search":
                # Include recent confirmed writes until the semantic index can recall them.
                fresh=sorted((r for r in recent.values() if not r.get("deleted") and r["id"] not in rows),
                             key=lambda r:r["updated"],reverse=True)
                return {"records":[*list(rows.values()),*fresh[:8]]}
            return {"records":sorted(rows.values(),key=lambda r:r["updated"],reverse=True)}
        now=datetime.now(timezone.utc)
        text=body.get("text","").strip()
        if action in ("memory.save","memory.update") and not 1<=len(text)<=4000:
            raise ValueError("记忆应在 1 至 4000 字以内。")
        if action=="memory.save":
            existing=next((r for r in recent.values() if r.get("text")==text and not r.get("deleted")),None)
            if existing:return {"saved":True,"record":existing}
            response=c.batch_create_memory_records(memoryId=memory_id,records=[{"requestIdentifier":str(uuid.uuid4()),
                "namespaces":[namespace],"content":{"text":text},"timestamp":now,"metadata":{"origin":{"stringValue":origin},**({"sourceSession":{"stringValue":body["sourceSession"]}} if body.get("sourceSession") else {})}}])
            if response["failedRecords"] or not response["successfulRecords"]:raise RuntimeError("Memory write failed")
            key=response["successfulRecords"][0]["memoryRecordId"]
        elif action in ("memory.update","memory.delete"):
            key=body["id"]
            prior=recent.get(key)
            if prior and prior.get("deleted"):
                if action=="memory.delete":return {"deleted":True}
                raise ValueError("记忆已删除。")
            if prior:
                category=prior.get("category","preferences")
            else:
                for kind in dict.fromkeys([category,*CATEGORIES]):
                    ns=base+kind+"/"
                    try:record=c.get_memory_record(memoryId=memory_id,namespace=ns,memoryRecordId=key)["memoryRecord"]
                    except c.exceptions.ResourceNotFoundException:continue
                    if ns in record["namespaces"]:
                        category=kind
                        prior=record_view(record,kind)
                        break
                else:raise ValueError("记忆不存在。")
            namespace=base+category+"/"
            scope["namespace"]=namespace
            if action=="memory.update":
                result=c.batch_update_memory_records(memoryId=memory_id,records=[{"memoryRecordId":key,"timestamp":now,
                    "content":{"text":text},"sourceNamespaces":[namespace],"metadata":{"origin":{"stringValue":origin},**({"sourceSession":{"stringValue":prior["sourceSession"]}} if prior and prior.get("sourceSession") else {})}}])
                if result["failedRecords"] or not result["successfulRecords"]:raise RuntimeError("Memory update failed")
            else:c.delete_memory_record(**scope,memoryRecordId=key)
        else:raise ValueError("不支持的记忆操作。")
        source=body.get("sourceSession") if action=="memory.save" else (prior or {}).get("sourceSession")
        row={"id":key,"updated":now.isoformat(),"origin":origin,"category":category}
        if source:row["sourceSession"]=source
        if action=="memory.delete":row["deleted"]=True
        else:row["text"]=text
        path=root/(hashlib.sha256(key.encode()).hexdigest()+".json")
        tmp=path.with_suffix(".tmp")
        tmp.write_text(json.dumps(row,ensure_ascii=False));tmp.replace(path)
        return {{"memory.save":"saved","memory.update":"updated","memory.delete":"deleted"}[action]:True,"record":row}


def remember_turn(actor,sid,mid,prompt,reply,skip=False,tools=()):
    boto3.client("bedrock-agentcore").create_event(memoryId=mid,actorId=actor,sessionId=sid,
        metadata={"sourceSession":{"stringValue":sid}},**({"extractionMode":"SKIP"} if skip else {}),
        eventTimestamp=datetime.now(timezone.utc),payload=[{"conversational":{"role":r,"content":{"text":v}}}
        for r,v in [("USER",prompt),("TOOL",json.dumps(tools,ensure_ascii=False) if tools else ""),("ASSISTANT",reply)] if v])
