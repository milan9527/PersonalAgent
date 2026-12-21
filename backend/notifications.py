"""Account-scoped inbox for system notifications."""
from psycopg.types.json import Jsonb


def task_finished(db, actor, run_id, prompt, result):
    failed = bool(result.get("error"))
    data = {"kind":"routine","title":"后台任务失败" if failed else "后台任务完成","message":prompt,
            "status":"failed" if failed else "done","runId":str(run_id)}
    db.execute("""INSERT INTO notifications(actor,source_key,data) VALUES(%s,%s,%s)
                  ON CONFLICT(actor,source_key) DO NOTHING""",(actor,"routine:"+str(run_id),Jsonb(data)))


def status(db, actor):
    return db.execute("""SELECT count(*) FILTER (WHERE read_at IS NULL) AS unread,
                                coalesce(max(id),0)::text AS latest
                         FROM notifications WHERE actor=%s""",(actor,)).fetchone()


def handle(db, actor, body):
    op=body.get("op","list")
    if op=="status":
        return status(db,actor)
    if op=="read":
        key=int(body["id"])
        db.execute("UPDATE notifications SET read_at=now() WHERE actor=%s AND id=%s AND read_at IS NULL",(actor,key))
        return status(db,actor)
    if op=="read-all":
        key=int(body["through"])
        db.execute("UPDATE notifications SET read_at=now() WHERE actor=%s AND id<=%s AND read_at IS NULL",(actor,key))
        return status(db,actor)
    if op!="list":
        raise ValueError("未知的通知操作。")
    before=int(body["before"]) if body.get("before") else None
    rows=db.execute("""SELECT id::text,created::text,read_at::text,data FROM notifications
                      WHERE actor=%s AND (%s::bigint IS NULL OR id<%s)
                      ORDER BY id DESC LIMIT 26""",(actor,before,before)).fetchall()
    return {"items":rows[:25],"next":rows[24]["id"] if len(rows)>25 else None,**status(db,actor)}
