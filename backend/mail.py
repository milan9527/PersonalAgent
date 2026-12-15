"""User-authorized mailbox connections. Network destinations are provider-owned."""
import email
import imaplib
import json
import os
import smtplib
import ssl
from email import policy
from email.message import EmailMessage

import boto3
from botocore.exceptions import ClientError

HOSTS = {
    "yahoo": ("imap.mail.yahoo.com","smtp.mail.yahoo.com"),
    "aol": ("imap.aol.com","smtp.aol.com"),
    "foxmail": ("imap.qq.com","smtp.qq.com"),
    "gmail": ("imap.gmail.com", "smtp.gmail.com"),
    "icloud": ("imap.mail.me.com", "smtp.mail.me.com"),
    "qq": ("imap.qq.com", "smtp.qq.com"),
    "exmail": ("imap.exmail.qq.com", "smtp.exmail.qq.com"),
    "163": ("imap.163.com", "smtp.163.com"),
    "126": ("imap.126.com", "smtp.126.com"),
    "yeah": ("imap.yeah.net", "smtp.yeah.net"),
}


class InboxAccessError(ValueError):
    """A user-facing failure when connecting to a mailbox."""


def open_inbox(box, provider, address, password):
    try:
        box.login(address, password)
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error as exc:
        raise InboxAccessError("邮箱拒绝登录。请检查 IMAP 是否启用，并核对客户端授权码。") from exc
    netease = provider in ("163", "126", "yeah")
    if netease and "ID" in box.capabilities:
        status, _ = box.xatom(
            "ID", '("name" "PersonalAgent" "version" "1.0" "vendor" "PersonalAgent" '
                  '"support-url" "https://github.com/milan9527/PersonalAgent")'
        )
        if status != "OK":
            raise InboxAccessError("网易已接受授权码，但未接受客户端标识。")
    status, data = box.select("INBOX", readonly=True)
    if status != "OK":
        if netease and any(b"unsafe login" in line.lower() for line in data if isinstance(line, bytes)):
            raise InboxAccessError("网易返回 Unsafe Login，已限制本次客户端访问。请登录网易邮箱网页版查看安全提醒，按网易提示完成验证后重试。")
        raise InboxAccessError("邮箱登录成功，但服务商拒绝打开收件箱。请在邮箱网页版核对 IMAP 访问设置。")


def secret_name(actor):
    return os.environ["MAIL_SECRET_PREFIX"]+"/"+actor


def get(actor):
    result=boto3.client("secretsmanager").get_secret_value(SecretId=secret_name(actor))
    return json.loads(result["SecretString"])


def connect(actor,provider,address,password):
    if provider not in HOSTS or not address or len(address)>254 or any(c in address for c in "\r\n<>") or not 1<=len(password)<=256:
        raise ValueError("邮箱连接参数无效。")
    domains={"qq.com":"qq","foxmail.com":"foxmail","163.com":"163","126.com":"126","yeah.net":"yeah",
             "gmail.com":"gmail","icloud.com":"icloud","yahoo.com":"yahoo","aol.com":"aol",
             "hotmail.com":"microsoft","live.com":"microsoft","outlook.com":"microsoft"}
    known=domains.get(address.rsplit("@",1)[-1].lower())
    if known and known!=provider:raise ValueError("邮箱域名与所选服务商不匹配。")
    with imaplib.IMAP4_SSL(HOSTS[provider][0],ssl_context=ssl.create_default_context(),timeout=12) as box:
        open_inbox(box,provider,address,password)
    store_secret(actor,{"provider":provider,"address":address,"password":password})


def store_secret(actor,account):
    sm=boto3.client("secretsmanager")
    data=json.dumps(account)
    try:sm.create_secret(Name=secret_name(actor),SecretString=data)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("ResourceExistsException","InvalidRequestException"):raise
        if sm.describe_secret(SecretId=secret_name(actor)).get("DeletedDate"): sm.restore_secret(SecretId=secret_name(actor))
        sm.put_secret_value(SecretId=secret_name(actor),SecretString=data)


def inbox(actor):
    acct=get(actor)
    if acct["provider"]=="microsoft":
        from backend import microsoft
        return microsoft.inbox(actor)
    with imaplib.IMAP4_SSL(HOSTS[acct["provider"]][0],ssl_context=ssl.create_default_context(),timeout=10) as box:
        open_inbox(box,acct["provider"],acct["address"],acct["password"])
        status,data=box.uid("search",None,"ALL")
        if status!="OK":raise RuntimeError("IMAP search failed")
        results=[]
        validity=box.response("UIDVALIDITY")[1]
        for uid in reversed(data[0].split()[-8:]):
            status,parts=box.uid("fetch",uid,"(BODY.PEEK[]<0.40000>)")
            if status!="OK":continue
            raw=next((x[1] for x in parts if isinstance(x,tuple)),None)
            if not raw:continue
            msg=email.message_from_bytes(raw,policy=policy.default)
            part=msg.get_body(preferencelist=("plain",))
            results.append({"marker":str(msg.get("Message-ID") or (str(validity)+":"+uid.decode())), "from":str(msg.get("From",""))[:300],"subject":str(msg.get("Subject",""))[:300],
                "date":str(msg.get("Date","")),"body":str(part.get_content())[:2200] if part else ""})
        return results


def send(actor,draft):
    acct=get(actor)
    if acct["provider"]=="microsoft":
        from backend import microsoft
        return microsoft.send(actor,draft)
    msg=EmailMessage();msg["From"]=acct["address"];msg["To"]=draft["to"];msg["Subject"]=draft["subject"]
    msg["Message-ID"]=f'<{draft["id"]}@{acct["address"].rsplit("@",1)[-1]}>'
    msg.set_content(draft["body"])
    if acct["provider"]=="icloud":
        with smtplib.SMTP(HOSTS["icloud"][1],587,timeout=12) as server:
            server.starttls(context=ssl.create_default_context());server.login(acct["address"],acct["password"]);server.send_message(msg)
    else:
        with smtplib.SMTP_SSL(HOSTS[acct["provider"]][1],465,timeout=12,context=ssl.create_default_context()) as server:
            server.login(acct["address"],acct["password"]);server.send_message(msg)


def calendars(actor, op, calendar_id=None, event=None, zone="UTC"):
    import hashlib
    from datetime import datetime, date, timedelta, timezone
    from zoneinfo import ZoneInfo
    import caldav
    import icalendar
    acct=get(actor)
    if acct["provider"]!="icloud":raise ValueError("此连接需要 iCloud 日历账号。")
    tz=ZoneInfo(zone)
    with caldav.DAVClient(url="https://caldav.icloud.com/",username=acct["address"],password=acct["password"],timeout=12) as client:
        items=client.principal().calendars()
        ids={hashlib.sha256(str(c.url).encode()).hexdigest():c for c in items}
        if op=="list":return [{"id":k,"name":str(v.get_display_name())} for k,v in ids.items()]
        if calendar_id not in ids:raise ValueError("日历不存在。")
        target=ids[calendar_id]
        if op=="publish":
            start=event["date"];last=event["endDate"] or start
            if event["time"]:
                begin=datetime.fromisoformat(start+"T"+event["time"]).replace(tzinfo=tz).astimezone(timezone.utc)
                end=datetime.fromisoformat(last+"T"+event["endTime"]).replace(tzinfo=tz).astimezone(timezone.utc)
            else:
                begin=date.fromisoformat(start);end=date.fromisoformat(last)+timedelta(days=1)
            uid=event["id"]+"@personal-assistant"
            try:target.event_by_uid(uid)
            except caldav.error.NotFoundError:
                cal=icalendar.Calendar();cal.add("prodid","-//Personal Assistant//ZH");cal.add("version","2.0")
                entry=icalendar.Event()
                for k,v in {"uid":uid,"summary":event["title"],"dtstamp":datetime.now(timezone.utc),"dtstart":begin,"dtend":end}.items():entry.add(k,v)
                cal.add_component(entry);target.save_event(cal.to_ical().decode(),no_overwrite=True)
            return {"saved":True}
        if op!="import":raise ValueError("未知操作。")
        now=datetime.now(tz)
        rows=[]
        for item in target.search(start=now,end=now+timedelta(days=30),event=True,expand=True):
            for entry in item.icalendar_instance.walk("VEVENT"):
                start=entry.decoded("DTSTART")
                end=entry.decoded("DTEND") if entry.get("DTEND") else start+entry.decoded("DURATION") if entry.get("DURATION") else start+timedelta(minutes=30) if isinstance(start,datetime) else start+timedelta(days=1)
                if isinstance(start,datetime):
                    start=start.astimezone(tz) if start.tzinfo else start;end=end.astimezone(tz) if end.tzinfo else end
                    day=start.date().isoformat();last=end.date().isoformat();clock=start.strftime("%H:%M");stop=end.strftime("%H:%M")
                else:
                    day=start.isoformat();last=(end-timedelta(days=1)).isoformat();clock=stop=""
                rows.append({"title":str(entry.get("SUMMARY","日程"))[:240],"date":day,"endDate":last if last!=day else "","time":clock,"endTime":stop})
                if len(rows)>=100:return rows
        return rows
