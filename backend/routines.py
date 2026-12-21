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

from backend import channels, mail, users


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
    return 200,{"items":rows}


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


def run(db, key, scheduled_at, invoke, *, now=None):
    # This session lock is released by PostgreSQL if the Lambda process exits.
    lock=db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS acquired",("routine:"+str(key),)).fetchone()
    if not lock["acquired"]:
        return {"status":"running"}
    try:
        with db.transaction():
            row=db.execute("SELECT * FROM routines WHERE id=%s",(key,)).fetchone()
            start=now or datetime.now(timezone.utc)
            if not row:
                discard(key)
                return {"status":"removed"}
            # Scheduler events operate at minute precision. Ignore duplicates and delayed
            # deliveries that precede the occurrence still recorded in RDS.
            if (row["due"] > scheduled_at + timedelta(seconds=59) or row["due"] > start or
                    row["lease_until"] and row["lease_until"] >= start):
                return {"status":"stale"}
            actor=str(row["actor"])
            agenda=users.entries(db,actor,"events")

        mark=row["mail_marker"]
        inbox=[]
        try:
            if row["on_mail"]:
                messages=mail.inbox(actor)
                current=messages[0]["marker"] if messages else ""
                if mark is not None and current!=mark:
                    for message in messages:
                        if message["marker"]==mark:
                            break
                        inbox.append(message)
                mark=current
            elif row["sync_mail"]:
                inbox=mail.inbox(actor)
            result = None
        except Exception:
            result={"error":"后台任务无法获取邮箱，请检查邮箱连接。"}

        sid=None
        if result is not None or not row["on_mail"] or inbox:
            with db.transaction():
                sid=users.conversation(db,actor,None)
            if result is None:
                payload={"prompt":row["prompt"],"background":True,"actor":actor,"timeZone":row["zone"],"agenda":agenda,"inbox":inbox}
                try:
                    result=invoke(payload,sid)
                except Exception:
                    result={"error":"后台任务调用失败，请稍后重试。"}

        with db.transaction():
            current=db.execute("SELECT due FROM routines WHERE id=%s FOR UPDATE",(key,)).fetchone()
            if not current or current["due"]!=row["due"]:
                return {"status":"removed"}
            if result is not None:
                channels.save_drafts(db,actor,result)
                for draft in result.get("emails",[]):
                    db.execute("INSERT INTO entries VALUES(%s,'outbox',%s,%s) ON CONFLICT DO NOTHING",
                               (actor,draft["id"],Jsonb({**draft,"status":"draft"})))
                users.audit(db,actor,{"routine":row["prompt"],"sessionId":sid,**result})
            following=next_due(row,scheduled_at,now or datetime.now(timezone.utc))
            if following:
                db.execute("UPDATE routines SET due=%s,mail_marker=%s,lease=NULL,lease_until=NULL WHERE id=%s",(following,mark,key))
            else:
                db.execute("DELETE FROM routines WHERE id=%s",(key,))

        if result is not None and row["notify_mail"]:
            try:
                address=mail.get(actor)["address"]
                mail.send(actor,{"to":address,"id":sid,"subject":"个人助理 · 后台任务结果",
                                 "body":row["prompt"]+"\n\n"+(result.get("reply") or result.get("error",""))})
            except Exception:
                users.audit(db,actor,{"routine":row["prompt"],"error":"邮件通知投递未确认，可在活动记录中查看任务结果。"})
        return {"status":"done" if result is not None else "no_new_mail"}
    finally:
        db.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))",("routine:"+str(key),))


def handle_event(event, _context):
    from backend.api import invoke
    if not os.getenv("DB_APP_PASSWORD"):
        os.environ["DB_APP_PASSWORD"]=boto3.client("secretsmanager").get_secret_value(
            SecretId=os.environ["DB_APP_SECRET_ARN"])["SecretString"]
    key=uuid.UUID(event["routineId"])
    time=datetime.fromisoformat(event["scheduledAt"])
    if time.tzinfo is None:
        raise ValueError("Expected timezone-aware scheduled time")
    with users.connect() as db:
        db.autocommit=True
        return run(db,key,time,invoke)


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
