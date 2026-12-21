"""Account-scoped history for web, messaging apps and background conversations."""
from datetime import datetime
import uuid
import os

from psycopg.types.json import Jsonb
from shared import bedrock_models


def cursor(body):
    mark = body.get("before")
    if mark is None:
        return None, ""
    if not isinstance(mark, list) or len(mark) != 2 or not isinstance(mark[1], str) or len(mark[1]) > 64:
        raise ValueError("翻页位置无效")
    stamp = datetime.fromisoformat(mark[0])
    if not stamp.tzinfo:
        raise ValueError("时间需包含时区")
    return stamp, mark[1]


def page(rows, limit):
    items = rows[:limit]
    return {"items": items, "next": [items[-1]["created"], items[-1]["id"]] if len(rows) > limit else None}


def handle(db, actor, body):
    op = body.get("op", "list")
    if op in ("models","model") and os.getenv("CHAT_MODEL_PROVIDER")=="external":
        if op=="models":return {"default":None,"items":[]}
        raise ValueError("当前环境使用外部模型服务。")
    if op == "models":
        return {"default":bedrock_models.default_model(),"items":bedrock_models.catalog()}
    if op == "create":
        sid = str(uuid.uuid4())
        project=str(uuid.UUID(body["projectId"])) if body.get("projectId") else None
        title="项目 · "+str(body.get("projectTitle") or "新会话")[:60] if project else None
        db.execute("INSERT INTO conversations(id,actor,listed,project_id,title,model_id) VALUES (%s,%s,true,%s,%s,%s)", (sid, actor,project,title,bedrock_models.selected(body["modelId"]) if body.get("modelId") else None))
        return {"id": sid, "title": "新会话"}
    if op == "list":
        project=str(uuid.UUID(body["projectId"])) if body.get("projectId") else None
        term = body.get("search", "").strip()
        if len(term) > 100:
            raise ValueError("搜索词过长")
        stamp, key = cursor(body)
        rows = db.execute("""
            WITH threads AS (
                SELECT c.id::text, coalesce(c.title, left(CASE WHEN a.created < j.created OR j.created IS NULL
                            THEN a.prompt ELSE j.prompt END,72), '新会话') AS title,
                       coalesce(CASE WHEN a.source='routine' AND (j.created IS NULL OR a.created < j.created)
                            THEN 'routine' ELSE j.source END, a.source, 'web') AS source,
                       greatest(c.created, last_job.created, last_activity.created) AS touched
                FROM conversations c
                LEFT JOIN LATERAL (
                    SELECT created,payload->>'prompt' AS prompt,coalesce(payload->>'channel',
                        CASE WHEN payload ? 'routineRun' THEN 'routine' WHEN payload ? 'goalId' THEN 'goal' ELSE 'web' END) AS source
                    FROM assistant_jobs WHERE actor=c.actor AND sid=c.id AND payload ? 'prompt' ORDER BY created,id LIMIT 1
                ) j ON true
                LEFT JOIN LATERAL (
                    SELECT created,coalesce(data->>'prompt',data->>'routine') AS prompt,
                        CASE WHEN data ? 'routine' THEN 'routine' ELSE 'web' END AS source
                    FROM activity WHERE actor=c.actor AND data->>'sessionId'=c.id::text ORDER BY id LIMIT 1
                ) a ON true
                LEFT JOIN LATERAL (
                    SELECT created FROM assistant_jobs WHERE actor=c.actor AND sid=c.id AND payload ? 'prompt'
                    ORDER BY created DESC,id DESC LIMIT 1
                ) last_job ON true
                LEFT JOIN LATERAL (
                    SELECT created FROM activity WHERE actor=c.actor AND data->>'sessionId'=c.id::text ORDER BY id DESC LIMIT 1
                ) last_activity ON true
                WHERE c.actor=%s AND (%s::uuid IS NULL OR c.project_id=%s) AND (c.listed OR j.created IS NOT NULL OR a.created IS NOT NULL)
            ) SELECT id,title,source,touched::text AS created FROM threads
              WHERE strpos(lower(title),lower(%s))>0 AND (%s::timestamptz IS NULL OR (touched,id)<(%s,%s))
              ORDER BY touched DESC,id DESC LIMIT 31
        """, (actor, project,project,term, stamp, stamp, key)).fetchall()
        return page(rows, 30)
    sid = str(uuid.UUID(body["id"]))
    lock = " FOR UPDATE" if op in ("delete","model") else ""
    thread = db.execute("SELECT model_id FROM conversations WHERE actor=%s AND id=%s"+lock,(actor,sid)).fetchone()
    if not thread:
        raise ValueError("会话不存在")
    if op == "model":
        model = bedrock_models.selected(body.get("modelId"))
        db.execute("UPDATE conversations SET model_id=%s WHERE actor=%s AND id=%s",(model,actor,sid))
        return {"id":sid,"modelId":model}
    if op == "delete":
        # Preserve a connected messaging channel and start its next conversation empty.
        links = db.execute("SELECT channel FROM channel_links WHERE actor=%s AND sid=%s FOR UPDATE",(actor,sid)).fetchall()
        jobs = db.execute("SELECT status FROM assistant_jobs WHERE actor=%s AND sid=%s FOR UPDATE",(actor,sid)).fetchall()
        delivery = db.execute("""SELECT 1 FROM channel_deliveries d JOIN assistant_jobs j ON j.id=d.job
                                WHERE j.actor=%s AND j.sid=%s AND d.status IN ('pending','sending') LIMIT 1""",
                              (actor,sid)).fetchone()
        if delivery or any(j["status"] in ("queued","running") for j in jobs):
            raise ValueError("此会话还有任务正在处理，请在完成后删除。")
        if links:
            fresh = str(uuid.uuid4())
            db.execute("INSERT INTO conversations(id,actor) VALUES(%s,%s)",(fresh,actor))
            db.execute("UPDATE channel_links SET sid=%s WHERE actor=%s AND sid=%s",(fresh,actor,sid))
            db.execute("UPDATE assistant_jobs SET sid=%s WHERE actor=%s AND sid=%s AND NOT (payload ? 'prompt')",(fresh,actor,sid))
        db.execute("DELETE FROM assistant_jobs WHERE actor=%s AND sid=%s",(actor,sid))
        db.execute("DELETE FROM activity WHERE actor=%s AND data->>'sessionId'=%s",(actor,sid))
        db.execute("DELETE FROM conversations WHERE actor=%s AND id=%s",(actor,sid))
        db.execute("INSERT INTO assistant_jobs(id,actor,sid,payload) VALUES (%s,%s,%s,%s)",
                   (uuid.uuid4(),actor,sid,Jsonb({"action":"conversation.purge","actor":str(actor)})))
        return {"deleted":sid}
    if op == "rename":
        title = body["title"].strip()
        if not 1 <= len(title) <= 72:
            raise ValueError("会话标题需 1 至 72 个字符")
        db.execute("UPDATE conversations SET title=%s WHERE actor=%s AND id=%s", (title,actor,sid))
        return {"id": sid, "title": title}
    if op != "messages":
        raise ValueError("未知会话操作")
    stamp, key = cursor(body)
    rows = db.execute("""
        WITH turns AS (
            SELECT 'j-'||j.id::text AS id,j.created,j.payload->>'prompt' AS prompt,j.status,j.result
              FROM assistant_jobs j WHERE j.actor=%s AND j.sid=%s AND j.payload ? 'prompt' AND
                (NOT (j.payload ? 'routineRun') OR NOT EXISTS (
                    SELECT 1 FROM activity a WHERE a.actor=j.actor AND a.data->>'sessionId'=j.sid::text
                    AND a.data->>'routineRunId'=j.id::text
                )) AND
                (j.status!='done' OR NOT EXISTS (
                    SELECT 1 FROM activity a WHERE a.actor=j.actor AND a.data->>'sessionId'=j.sid::text
                    AND a.created>=j.created AND a.data->>'prompt'=j.payload->>'prompt'
                    AND a.data->>'reply'=j.result->>'reply'
                ))
            UNION ALL
            SELECT 'a-'||lpad(a.id::text,20,'0'),a.created,coalesce(a.data->>'prompt',a.data->>'routine'),
                CASE WHEN a.data ? 'error' THEN 'failed' ELSE 'done' END,a.data
              FROM activity a WHERE a.actor=%s AND a.data->>'sessionId'=%s
                AND (a.data ? 'prompt' OR a.data ? 'routine')
        ) SELECT id,created::text AS created,prompt,status,result FROM turns t
          WHERE (%s::timestamptz IS NULL OR (t.created,id)<(%s,%s))
          ORDER BY t.created DESC,id DESC LIMIT 26
    """, (actor, sid, actor, sid, stamp, stamp, key)).fetchall()
    return {**page(rows,25),"modelId":thread["model_id"] or bedrock_models.default_model()}
