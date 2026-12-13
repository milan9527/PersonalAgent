"""Account-scoped history for web, messaging apps and background conversations."""
from datetime import datetime
import uuid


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
    if op == "create":
        sid = str(uuid.uuid4())
        project=str(uuid.UUID(body["projectId"])) if body.get("projectId") else None
        title="项目 · "+str(body.get("projectTitle") or "新会话")[:60] if project else None
        db.execute("INSERT INTO conversations(id,actor,listed,project_id,title) VALUES (%s,%s,true,%s,%s)", (sid, actor,project,title))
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
                        CASE WHEN payload ? 'goalId' THEN 'goal' ELSE 'web' END) AS source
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
    if not db.execute("SELECT 1 FROM conversations WHERE actor=%s AND id=%s", (actor,sid)).fetchone():
        raise ValueError("会话不存在")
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
    return page(rows, 25)
