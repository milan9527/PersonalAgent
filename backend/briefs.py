"""Account-local morning briefs with persistent delivery preferences and quiet hours."""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from backend import users

DEFAULT={"enabled":False,"at":"08:00","quietFrom":"22:00","quietTo":"07:00","zone":"UTC"}


def clock(value):
    stamp=time.fromisoformat(value)
    if stamp.tzinfo or len(value)!=5:raise ValueError("请选择时刻。")
    return stamp


def delivery(prefs,now,include_today=True):
    zone=ZoneInfo(prefs["zone"]);today=now.astimezone(zone).date()
    early,late=clock(prefs["quietFrom"]),clock(prefs["quietTo"])
    for i in range(0 if include_today else 1,4):
        day=today+timedelta(days=i)
        target=datetime.combine(day,clock(prefs["at"]),zone)
        t=target.time()
        if early<late and early<=t<late:target=datetime.combine(day,late,zone)
        elif early>late and (t>=early or t<late):
            target=datetime.combine(day+timedelta(days=t>=early),late,zone)
        if target>now:return target.astimezone(timezone.utc)
    raise ValueError("晨报时间无效。")


def make(db,actor,zone,now):
    today=now.astimezone(ZoneInfo(zone)).date().isoformat()
    events=[e for e in users.entries(db,actor,"events") if e.get("date","")<=today<=(e.get("endDate") or e.get("date",""))]
    events.sort(key=lambda e:e.get("time",""))
    goals=[{"id":g["id"],"title":g["title"],"next":next((s["text"] for s in g["steps"] if not s["done"]),"")} for g in users.entries(db,actor,"goals") if not g["complete"]]
    snap=db.execute("SELECT value FROM entries WHERE actor=%s AND kind='mail' AND key='inbox'",(actor,)).fetchone()
    mail=[{"subject":m.get("subject",""),"from":m.get("from",""),"date":m.get("date","")} for m in (snap["value"] if snap else [])[:8]]
    # Match explicit meeting titles before displaying related correspondence.
    agenda=[{"time":e.get("time",""),"title":e.get("title",""),"mail":[m["subject"] for m in mail if
        len(e.get("title","").strip())>=2 and e["title"].casefold() in m["subject"].casefold()]} for e in events]
    report={"date":today,"created":now.isoformat(),"agenda":agenda,"mail":mail,"goals":goals,"hasSnapshot":bool(snap)}
    db.execute("""INSERT INTO daily_briefs(actor,day,value) VALUES(%s,%s,%s) ON CONFLICT(actor,day)
                  DO UPDATE SET value=excluded.value""",(actor,today,Jsonb(report)))
    return report


def handle(db,actor,body):
    op=body.get("op","list");now=datetime.now(timezone.utc)
    if op=="status":
        row=db.execute("SELECT value->>'date' AS day,value->>'created' AS created FROM daily_briefs WHERE actor=%s ORDER BY day DESC LIMIT 1",(actor,)).fetchone()
        return {"latest":row}
    zone=body.get("zone","UTC");ZoneInfo(zone)
    db.execute("INSERT INTO brief_settings(actor,prefs) VALUES(%s,%s) ON CONFLICT DO NOTHING",(actor,Jsonb({**DEFAULT,"zone":zone})))
    row=db.execute("SELECT prefs,due FROM brief_settings WHERE actor=%s FOR UPDATE",(actor,)).fetchone()
    prefs=row["prefs"];due=row["due"]
    if op=="settings":
        if type(body.get("enabled")) is not bool:raise ValueError("时程无效。")
        prefs={k:body[k] for k in DEFAULT}
        for field in ("at","quietFrom","quietTo"):clock(prefs[field])
        due=delivery(prefs,now) if prefs["enabled"] else None
    elif op=="snooze":
        if not prefs["enabled"]:raise ValueError("晨报未启用。")
        delay=body.get("minutes",60)
        if delay not in (60,1440):raise ValueError("推迟时长无效。")
        proposed=max(now,due or now)+timedelta(minutes=delay)
        local=proposed.astimezone(ZoneInfo(prefs["zone"]))
        due=delivery({**prefs,"at":local.strftime("%H:%M")},proposed-timedelta(minutes=1))
    elif op=="generate":make(db,actor,prefs["zone"],now)
    elif op!="list":raise ValueError("未知晨报操作。")
    if op in ("settings","snooze"):
        db.execute("UPDATE brief_settings SET prefs=%s,due=%s WHERE actor=%s",(Jsonb(prefs),due,actor))
    reports=db.execute("SELECT value FROM daily_briefs WHERE actor=%s ORDER BY day DESC LIMIT 7",(actor,)).fetchall()
    return {"settings":prefs,"next":due.isoformat() if due else None,"reports":[r["value"] for r in reports]}


def tick(db):
    row=db.execute("""SELECT actor::text,prefs FROM brief_settings WHERE due<=now()
                      ORDER BY due LIMIT 1 FOR UPDATE SKIP LOCKED""").fetchone()
    if not row:return False
    actor,prefs=row["actor"],row["prefs"];now=datetime.now(timezone.utc)
    local=now.astimezone(ZoneInfo(prefs["zone"])).time()
    start,end=clock(prefs["quietFrom"]),clock(prefs["quietTo"])
    quiet=start<=local<end if start<=end else local>=start or local<end
    if not quiet:make(db,actor,prefs["zone"],now)
    next_time=delivery({**prefs,"at":prefs["quietTo"]} if quiet else prefs,now,include_today=quiet)
    db.execute("UPDATE brief_settings SET due=%s WHERE actor=%s",(next_time,actor))
    return True


def deliver_scheduled(stopping):
    import logging
    while not stopping.is_set():
        try:
            with users.connect() as db:
                delivered=tick(db)
            if delivered:continue
        except Exception as exc:
            logging.warning("Morning brief delivery: %s",type(exc).__name__)
        stopping.wait(10)
