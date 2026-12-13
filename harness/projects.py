"""Versioned, account-owned project instructions and reference excerpts on EFS."""
import fcntl
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from harness import documents


def path_for(root, key):
    return root/"projects"/str(uuid.UUID(key))


def revisions(folder):
    return sorted(int(p.stem) for p in folder.glob("*.json") if p.stem.isdigit())


def load(folder, version=None):
    versions=revisions(folder)
    if not versions:raise ValueError("项目不存在。")
    version=versions[-1] if version is None else version
    if type(version)!=int or version not in versions:raise ValueError("找不到该项目版本。")
    return json.loads((folder/(str(version)+".json")).read_text())


def summary(project):
    return {**project,"files":[{k:v for k,v in f.items() if k!="lines"} for f in project["files"]]}


def manage(root, action, body):
    base=root/"projects"
    if action=="projects.list":
        items=[]
        for folder in base.glob("*"):
            if folder.is_dir() and revisions(folder):items.append(summary(load(folder)))
        return {"items":sorted(items,key=lambda p:p["updated"],reverse=True)}
    key=str(uuid.uuid4()) if action=="projects.create" else str(uuid.UUID(body["id"]))
    folder=path_for(root,key)
    if action=="projects.get":
        project=load(folder,body.get("version"))
        return {"project":summary(project),"versions":revisions(folder)}
    if action=="projects.source":
        project=load(folder,body["version"])
        source=next((f for f in project["files"] if f["id"]==body.get("fileId")),None)
        if not source:raise ValueError("此版本没有该来源。")
        return {"title":source["title"],"content":source["lines"],"note":source["note"]}
    if action not in ("projects.create","projects.edit","projects.restore"):
        raise ValueError("未知项目操作。")
    if action=="projects.create":folder.mkdir(mode=0o700,parents=True)
    if not folder.is_dir():raise ValueError("项目不存在。")
    with (folder/".lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        prior=revisions(folder)
        if prior and body.get("expected")!=prior[-1]:
            raise ValueError("项目已被更新，请刷新后再保存。")
        if action=="projects.restore":
            project=load(folder,body["version"])
        else:
            title=body.get("title","").strip()
            instructions=body.get("instructions","").strip()
            ids=body.get("fileIds",[])
            if not title or len(title)>160 or len(instructions)>3000 or not isinstance(ids,list) or len(ids)>8 or len(set(ids))!=len(ids):
                raise ValueError("请输入项目名称、最多 3000 字的指令，选择最多八份文件。")
            files=[]
            old={f["id"]:f for f in load(folder)["files"]} if prior else {}
            for fid in ids:
                if fid in old:
                    files.append(old[fid])
                    continue
                doc=documents.read(root/"documents",fid)
                text=doc.get("content","")
                lines="\n".join(f"L{i} {line}" for i,line in enumerate(text[:16000].splitlines(),1))
                files.append({"id":fid,"title":doc["title"],"lines":lines,"note":
                    ("已收录前 16000 字。" if len(text)>16000 else "")+doc.get("note","")})
            project={"id":key,"title":title,"instructions":instructions,"files":files}
        project.update(version=(prior[-1]+1 if prior else 1),updated=datetime.now(timezone.utc).isoformat())
        tmp=folder/".writing";tmp.write_text(json.dumps(project,ensure_ascii=False))
        os.replace(tmp,folder/(str(project["version"])+".json"))
        return {"project":summary(project)}


def context(root,key):
    project=load(path_for(root,key))
    refs=[];material=[]
    for i,source in enumerate(project["files"],1):
        ref={"projectId":project["id"],"version":project["version"],"fileId":source["id"],"title":source["title"],"label":f"S{i}"}
        refs.append(ref)
        material.append({**ref,"lines":source["lines"][:6500],"note":source["note"]+(" 对话中仅载入前 6500 字符。" if len(source["lines"])>6500 else "")})
    text=json.dumps({"项目":project["title"],"用户设置的项目指令":project["instructions"],"资料摘录":material},ensure_ascii=False)
    return text,refs
