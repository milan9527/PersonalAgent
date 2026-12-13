"""Long-running personal goals, checklists and assistant reviews in PostgreSQL."""
import uuid

from psycopg.types.json import Jsonb
from backend import users


def change(db, actor, body):
    op = body.get("op", "list")
    if op == "list":
        return {"items": users.entries(db, actor, "goals")}
    if op == "add":
        title = body["title"].strip()
        steps = [s.strip() for s in body.get("steps", []) if s.strip()]
        if not 1 <= len(title) <= 240 or len(steps) > 24 or any(len(s) > 300 for s in steps):
            raise ValueError("目标或步骤过长。")
        key = str(uuid.uuid4())
        goal = {"id": key, "title": title, "steps": [{"text": s, "done": False} for s in steps], "complete": False}
        db.execute("INSERT INTO entries VALUES(%s,'goals',%s,%s)", (actor, key, Jsonb(goal)))
        return {"goal": goal}
    key = str(uuid.UUID(body["id"]))
    row = db.execute("SELECT value FROM entries WHERE actor=%s AND kind='goals' AND key=%s FOR UPDATE",
                     (actor, key)).fetchone()
    if not row:
        raise ValueError("目标不存在。")
    goal = row["value"]
    if op == "remove":
        db.execute("DELETE FROM entries WHERE actor=%s AND kind='goals' AND key=%s", (actor, key))
        return {"removed": True}
    if op=="advance":
        if goal["complete"]:raise ValueError("该目标已完成。")
        index=next((i for i,step in enumerate(goal["steps"]) if not step["done"]),None)
        if index is None:raise ValueError("没有尚待推进的步骤。")
        step=goal["steps"][index]
        if step.get("job"):
            last=db.execute("SELECT status FROM assistant_jobs WHERE actor=%s AND id=%s",(actor,step["job"])).fetchone()
            if last and last["status"] in ("queued","running"):return {"job":step["job"]}
            if last and last["status"]=="done":return {"goal":goal}
        sid=users.conversation(db,actor,None);job=str(uuid.uuid4())
        previous="\n".join(s["text"]+"："+s.get("outcome","已由用户确认")[:500] for s in goal["steps"][:index] if s["done"])[-4800:]
        prompt="推进目标「"+goal["title"]+"」的当前步骤："+step["text"]+"。已经确认完成："+previous+"。给出本步成果，外发只生成待本人核对的草稿。"
        payload={"actor":actor,"goalId":key,"goalStep":index,"prompt":prompt,"timeZone":body.get("zone","UTC"),"agenda":users.entries(db,actor,"events")}
        db.execute("INSERT INTO assistant_jobs(id,actor,sid,payload) VALUES(%s,%s,%s,%s)",(job,actor,sid,Jsonb(payload)))
        step.update(job=job,sessionId=sid)
        db.execute("UPDATE entries SET value=%s WHERE actor=%s AND kind='goals' AND key=%s",(Jsonb(goal),actor,key))
        return {"job":job}
    if op == "review":
        sid = users.conversation(db, actor, None)
        steps = "\n".join(("[已完成] " if s["done"] else "[待完成] ") + s["text"] for s in goal["steps"])
        prompt = "帮我复盘这个个人目标，参考我的偏好、已有进度和日程，列出三个具体的下一步。\n目标：" + goal["title"] + "\n步骤：\n" + steps
        job = uuid.uuid4()
        payload = {"actor": actor, "goalId": key, "prompt": prompt, "agenda": users.entries(db,actor,"events"),
                   "timeZone": body.get("zone","UTC")}
        db.execute("INSERT INTO assistant_jobs(id,actor,sid,payload) VALUES(%s,%s,%s,%s)", (job,actor,sid,Jsonb(payload)))
        return {"job": str(job)}
    if op == "complete" and isinstance(body.get("done"), bool):
        goal["complete"] = body["done"]
    elif op == "step" and isinstance(body.get("done"), bool) and type(body.get("index")) is int and 0 <= body["index"] < len(goal["steps"]):
        goal["steps"][body["index"]]["done"] = body["done"]
    else:
        raise ValueError("无效目标操作。")
    db.execute("UPDATE entries SET value=%s WHERE actor=%s AND kind='goals' AND key=%s", (Jsonb(goal),actor,key))
    return {"goal": goal}


def checkpoint(db,actor,payload,job_id,result):
    key=payload["goalId"]
    row=db.execute("SELECT value FROM entries WHERE actor=%s AND kind='goals' AND key=%s FOR UPDATE",(actor,key)).fetchone()
    if not row:return
    goal=row["value"];step=goal["steps"][payload["goalStep"]]
    if step.get("job")!=str(job_id):return
    step.update(outcome=result.get("error") or result.get("reply",""),status="failed" if result.get("error") else "review")
    db.execute("UPDATE entries SET value=%s WHERE actor=%s AND kind='goals' AND key=%s",(Jsonb(goal),actor,key))
