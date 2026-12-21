"""EventBridge schedules and RDS-backed execution for personal routines."""
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from psycopg.types.json import Jsonb

from backend import channels, mail, notifications, users


def scheduler():
    return boto3.client("scheduler",config=Config(connect_timeout=3,read_timeout=5,
                        retries={"total_max_attempts":2,"mode":"standard"}))


def minute_at_or_after(value):
    floor = value.replace(second=0,microsecond=0)
    return floor + timedelta(minutes=1) if floor < value else floor


def schedule_options(row, now=None):
    now = now or datetime.now(timezone.utc)
    earliest = minute_at_or_after(now + timedelta(seconds=5))
    due = row["due"].astimezone(timezone.utc)
    days = row["repeat_days"]
    zone = ZoneInfo(row["zone"])
    schedule = {"FlexibleTimeWindow":{"Mode":"OFF"}}
    if row["on_mail"]:
        schedule.update(ScheduleExpression="rate(5 minutes)",StartDate=max(earliest,minute_at_or_after(due)))
    elif days:
        local = minute_at_or_after(due).astimezone(zone)
        day = ("MON","TUE","WED","THU","FRI","SAT","SUN")[local.weekday()]
        day_of_month, day_of_week = ("*","?") if days == 1 else ("?",day)
        schedule.update(ScheduleExpression=f"cron({local.minute} {local.hour} {day_of_month} * {day_of_week} *)",
                        ScheduleExpressionTimezone=row["zone"])
        if due > now:
            schedule["StartDate"] = due.replace(second=0,microsecond=0)-timedelta(seconds=1)
    else:
        target = max(earliest,minute_at_or_after(due))
        schedule.update(ScheduleExpression=f"at({target:%Y-%m-%dT%H:%M:%S})",ActionAfterCompletion="DELETE",
                        ScheduleExpressionTimezone="UTC")
    return schedule


def ensure(row, client=None):
    if not os.getenv("ROUTINE_SCHEDULE_GROUP"):
        raise RuntimeError("EventBridge Scheduler has not been configured")
    client = client or scheduler()
    key = str(uuid.UUID(str(row["id"])))
    target = {"Arn":os.environ["ROUTINE_FUNCTION_ARN"],"RoleArn":os.environ["ROUTINE_SCHEDULER_ROLE"],
              "Input":json.dumps({"routineId":key,"scheduledAt":"<aws.scheduler.scheduled-time>"}),
              "RetryPolicy":{"MaximumRetryAttempts":5,"MaximumEventAgeInSeconds":3600}}
    try:
        client.create_schedule(Name=key,GroupName=os.environ["ROUTINE_SCHEDULE_GROUP"],Target=target,**schedule_options(row))
        return True
    except client.exceptions.ConflictException:
        existing = client.get_schedule(Name=key,GroupName=os.environ["ROUTINE_SCHEDULE_GROUP"])
        if existing["Target"]["Arn"] != target["Arn"] or existing["Target"].get("Input") != target["Input"]:
            raise RuntimeError("Conflicting routine schedule") from None
        return False


def discard(key):
    if not os.getenv("ROUTINE_SCHEDULE_GROUP"):
        return
    try:
        scheduler().delete_schedule(Name=str(key),GroupName=os.environ["ROUTINE_SCHEDULE_GROUP"])
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            logging.warning("Routine schedule removal deferred: %s",exc.response["Error"]["Code"])
    except BotoCoreError as exc:
        logging.warning("Routine schedule removal deferred: %s",type(exc).__name__)


def manage(db, actor, body):
    op=body.get("op","list")
    if op in ("run","retry"):
        return enqueue(db,actor,body)
    if op=="add":
        try:
            zone=str(body["zone"])
            ZoneInfo(zone)
        except ZoneInfoNotFoundError:
            raise ValueError("无效的时区。") from None
        due=datetime.fromisoformat(body["due"])
        days=body["days"]
        if not due.tzinfo or not 1<=len(body["prompt"].strip())<=2000 or type(days) is not int or days not in (0,1,7):
            raise ValueError("任务频率或时间无效。")
        on_mail=body.get("onMail") is True
        if on_mail and not db.execute("SELECT 1 FROM entries WHERE actor=%s AND kind='mail' AND key='account'",(actor,)).fetchone():
            return 400,{"error":"请先连接要跟踪的邮箱。"}
        row=db.execute("""INSERT INTO routines(id,actor,prompt,zone,due,repeat_days,sync_mail,notify_mail,on_mail)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            (uuid.uuid4(),actor,body["prompt"].strip(),zone,due,days,body.get("syncMail") is True,
             body.get("notifyMail") is True,on_mail)).fetchone()
        ensure(row)
    elif op=="remove":
        row=db.execute("DELETE FROM routines WHERE actor=%s AND id=%s RETURNING id",
                       (actor,uuid.UUID(body["id"]))).fetchone()
        db.commit()
        if row:
            discard(row["id"])
    elif op!="list":
        raise ValueError("未知任务操作。")
    rows=db.execute("SELECT id::text,prompt,due::text,repeat_days,on_mail FROM routines WHERE actor=%s ORDER BY due",(actor,)).fetchall()
    db.commit()
    return 200,{"items":rows,"runs":recent(db,actor)}


def recent(db, actor):
    return db.execute("""SELECT id::text,sid::text,status,created::text,started::text,
                        payload->>'prompt' AS prompt,result->'progress' AS progress
                        FROM assistant_jobs WHERE actor=%s AND payload ? 'routineRun'
                        ORDER BY (status IN ('queued','running')) DESC,created DESC LIMIT 20""",(actor,)).fetchall()


def create_run(db, key, actor, prompt, zone, sync_mail, notify_mail, routine):
    row=db.execute("SELECT * FROM assistant_jobs WHERE id=%s AND actor=%s",(key,actor)).fetchone()
    if row:
        if "routineRun" not in row["payload"] or row["payload"]["prompt"]!=prompt:
            raise ValueError("提交编号已被使用。")
        return row
    sid=users.conversation(db,actor,None)
    data={"routineRun":str(routine) if routine is not None else "", "actor":str(actor),
          "prompt":prompt,"timeZone":zone,"background":True,"syncMail":sync_mail,"notifyMail":notify_mail}
    return db.execute("""INSERT INTO assistant_jobs(id,actor,sid,payload) VALUES(%s,%s,%s,%s) RETURNING *""",
                      (key,actor,sid,Jsonb(data))).fetchone()


def enqueue(db, actor, body):
    key=uuid.UUID(body["requestId"])
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("routine-run:"+str(key),))
    if body["op"]=="run":
        row=db.execute("SELECT * FROM routines WHERE id=%s AND actor=%s",(uuid.UUID(body["id"]),actor)).fetchone()
        if not row:
            return 404,{"error":"后台任务不存在。"}
        settings=(row["prompt"],row["zone"],row["sync_mail"] or row["on_mail"],row["notify_mail"],row["id"])
    elif body.get("activityId"):
        row=db.execute("""SELECT data->>'routine' AS prompt FROM activity
                          WHERE id=%s AND actor=%s AND data ? 'routine' AND data ? 'error'""",
                       (int(body["activityId"]),actor)).fetchone()
        if not row:
            return 404,{"error":"这条失败的后台任务记录已不存在。"}
        zone=body.get("zone","UTC")
        ZoneInfo(zone)
        settings=(row["prompt"],zone,False,False,None)
    else:
        row=db.execute("""SELECT payload FROM assistant_jobs
                          WHERE id=%s AND actor=%s AND status='failed' AND payload ? 'routineRun'""",
                       (uuid.UUID(body["id"]),actor)).fetchone()
        if not row:
            return 404,{"error":"这条失败的后台任务记录已不存在。"}
        data=row["payload"]
        settings=(data["prompt"],data["timeZone"],data["syncMail"],data["notifyMail"],data["routineRun"])
    job=create_run(db,key,actor,*settings)
    db.commit()
    if job["status"]=="queued":
        try:
            boto3.client("lambda",config=Config(connect_timeout=3,read_timeout=5,
                         retries={"total_max_attempts":2})).invoke(FunctionName=os.environ["ROUTINE_FUNCTION_ARN"],
                InvocationType="Event",Payload=json.dumps({"runId":str(key)}).encode())
        except (BotoCoreError,ClientError) as exc:
            logging.warning("Routine submission: %s",type(exc).__name__)
            with db.transaction():
                pending=db.execute("SELECT * FROM assistant_jobs WHERE id=%s AND status='queued' FOR UPDATE",(key,)).fetchone()
                if pending:
                    finish_run(db,pending,{"error":"暂时无法启动后台任务，请重试。"})
    return 202,{"runId":str(key)}


def next_due(row, started, now):
    if row["on_mail"]:
        interval = timedelta(minutes=5)
        base = started if started > row["due"] else row["due"]
        return base + (max(0,(now-base)//interval)+1)*interval
    if row["repeat_days"]:
        zone=ZoneInfo(row["zone"])
        original=row["due"].astimezone(zone)
        days=row["repeat_days"]
        latest=now.astimezone(zone)
        steps=max(0,(latest.date()-original.date()).days//days)
        following=original+timedelta(days=steps*days)
        if following <= latest:
            following+=timedelta(days=days)
        return following
    return None


def lock(db, namespace, key):
    return db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS acquired",
                      (namespace+str(key),)).fetchone()["acquired"]


def unlock(db, namespace, key):
    db.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))",(namespace+str(key),))


def record_progress(db, key):
    state={"stage":"starting","calls":0}
    def update(event):
        stage=event.get("stage")
        if not stage or stage=="answering" and state.get("stage")=="answering":
            return
        if stage=="tool":
            state.pop("toolLabel",None)
            state["calls"]+=1
        state.update({k:v for k,v in event.items() if k!="preview"})
        db.execute("UPDATE assistant_jobs SET result=%s WHERE id=%s AND status='running'",(Jsonb({"progress":state}),key))
    return update


def start_run(db, key):
    db.execute("""UPDATE assistant_jobs SET status='running',started=now(),result='{"progress":{"stage":"starting"}}'::jsonb
                  WHERE id=%s""",(key,))


def execute(db, job, invoke, *, inbox=None, initial_error=None):
    actor=str(job["actor"])
    data=job["payload"]
    if initial_error:
        return {"error":initial_error}
    if inbox is None:
        try:
            inbox=mail.inbox(actor) if data["syncMail"] else []
        except Exception:
            return {"error":"后台任务无法获取邮箱，请检查邮箱连接。"}
    agenda=users.entries(db,actor,"events")
    call={"prompt":data["prompt"],"background":True,"actor":actor,"timeZone":data["timeZone"],
          "agenda":agenda,"inbox":inbox}
    try:
        return invoke(call,str(job["sid"]),record_progress(db,job["id"]))
    except Exception as exc:
        logging.warning("Routine model invocation: %s",type(exc).__name__)
        return {"error":"后台任务未能完成，请从执行记录重试。"}


def finish_run(db, job, result):
    key,actor,sid=job["id"],str(job["actor"]),str(job["sid"])
    prompt=job["payload"]["prompt"]
    result={**result,"sessionId":sid}
    db.execute("UPDATE assistant_jobs SET status=%s,result=%s WHERE id=%s",
               ("failed" if result.get("error") else "done",Jsonb(result),key))
    channels.save_drafts(db,actor,result)
    for draft in result.get("emails",[]):
        db.execute("INSERT INTO entries VALUES(%s,'outbox',%s,%s) ON CONFLICT DO NOTHING",
                   (actor,draft["id"],Jsonb({**draft,"status":"draft"})))
    users.audit(db,actor,{"routine":prompt,"routineRunId":str(key),**result})
    notifications.task_finished(db,actor,key,prompt,result)
    return result


def notify_mail(db, job, result):
    if not job["payload"]["notifyMail"]:
        return
    actor=str(job["actor"])
    prompt=job["payload"]["prompt"]
    try:
        address=mail.get(actor)["address"]
        mail.send(actor,{"to":address,"id":str(job["sid"]),"subject":"个人助理 · 后台任务结果",
                         "body":prompt+"\n\n"+(result.get("reply") or result.get("error",""))})
    except Exception:
        users.audit(db,actor,{"routine":prompt,"error":"邮件通知投递未确认，可在个人通知中查看任务结果。"})


def run_manual(db, key, invoke):
    if not lock(db,"routine-run:",key):
        return {"status":"running"}
    try:
        with db.transaction():
            job=db.execute("SELECT * FROM assistant_jobs WHERE id=%s AND payload ? 'routineRun' FOR UPDATE",(key,)).fetchone()
            if not job or job["status"] in ("done","failed"):
                return {"status":"stale"}
            start_run(db,key)
        result=execute(db,job,invoke)
        with db.transaction():
            result=finish_run(db,job,result)
        notify_mail(db,job,result)
        return {"status":"done"}
    finally:
        unlock(db,"routine-run:",key)


def new_mail(row):
    messages=mail.inbox(str(row["actor"]))
    previous=row["mail_marker"]
    current=messages[0]["marker"] if messages else ""
    fresh=[]
    if previous is not None and previous!=current:
        for message in messages:
            if message["marker"]==previous:
                break
            fresh.append(message)
    return fresh,current


def advance(db, row, schedule, current_time, mark):
    current=db.execute("SELECT due FROM routines WHERE id=%s FOR UPDATE",(row["id"],)).fetchone()
    if not current or current["due"]!=row["due"]:
        return
    following=next_due(row,schedule,current_time)
    if following:
        db.execute("UPDATE routines SET due=%s,mail_marker=%s,lease=NULL,lease_until=NULL WHERE id=%s",
                   (following,mark,row["id"]))
    else:
        db.execute("DELETE FROM routines WHERE id=%s",(row["id"],))


def run(db, key, scheduled_at, invoke, *, now=None):
    # PostgreSQL releases the session lock if the Lambda process exits.
    if not lock(db,"routine:",key):
        return {"status":"running"}
    try:
        row=db.execute("SELECT * FROM routines WHERE id=%s",(key,)).fetchone()
        start=now or datetime.now(timezone.utc)
        if not row:
            discard(key)
            return {"status":"removed"}
        if (row["due"] > scheduled_at + timedelta(seconds=59) or row["due"] > start or
                row["lease_until"] and row["lease_until"] >= start):
            return {"status":"stale"}

        mark=row["mail_marker"]
        inbox,error=None,None
        if row["on_mail"]:
            try:
                inbox,mark=new_mail(row)
            except Exception:
                error="后台任务无法获取邮箱，请检查邮箱连接。"
            if inbox==[] and not error:
                with db.transaction():
                    advance(db,row,scheduled_at,now or datetime.now(timezone.utc),mark)
                return {"status":"no_new_mail"}

        run_id=uuid.uuid5(key,scheduled_at.astimezone(timezone.utc).isoformat())
        with db.transaction():
            job=create_run(db,run_id,row["actor"],row["prompt"],row["zone"],row["sync_mail"],row["notify_mail"],key)
            start_run(db,run_id)
        result=execute(db,job,invoke,inbox=inbox,initial_error=error)
        with db.transaction():
            result=finish_run(db,job,result)
            advance(db,row,scheduled_at,now or datetime.now(timezone.utc),mark)
        notify_mail(db,job,result)
        return {"status":"done"}
    finally:
        unlock(db,"routine:",key)


def handle_event(event, _context):
    from backend.api import invoke
    if not os.getenv("DB_APP_PASSWORD"):
        os.environ["DB_APP_PASSWORD"]=boto3.client("secretsmanager").get_secret_value(
            SecretId=os.environ["DB_APP_SECRET_ARN"])["SecretString"]
    with users.connect() as db:
        db.autocommit=True
        if "runId" in event:
            return run_manual(db,uuid.UUID(event["runId"]),invoke)
        key=uuid.UUID(event["routineId"])
        scheduled_at=datetime.fromisoformat(event["scheduledAt"])
        if scheduled_at.tzinfo is None:
            raise ValueError("Expected timezone-aware scheduled time")
        return run(db,key,scheduled_at,invoke)


def backfill():
    """Register existing plans after the previous ECS timer has been drained."""
    client=scheduler()
    target=boto3.client("lambda")
    now=datetime.now(timezone.utc)
    with users.connect() as db:
        db.execute("UPDATE routines SET lease=NULL,lease_until=NULL WHERE lease IS NOT NULL")
        rows=db.execute("SELECT * FROM routines ORDER BY due").fetchall()
    for row in rows:
        ensure(row,client)
        if row["repeat_days"] and not row["on_mail"] and row["due"]<=now:
            target.invoke(FunctionName=os.environ["ROUTINE_FUNCTION_ARN"],InvocationType="Event",
                          Payload=json.dumps({"routineId":str(row["id"]),"scheduledAt":now.isoformat()}).encode())
    print(f"Verified Scheduler registrations for {len(rows)} routines.",flush=True)


if __name__ == "__main__":
    backfill()
