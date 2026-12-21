"""Personal app API on ECS. The ECS task role invokes AgentCore using SigV4."""
import concurrent.futures
import hmac
import json
import logging
import os
import secrets
import signal
import uuid
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from botocore.exceptions import ClientError
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen

import boto3
from botocore.config import Config
from shared.http_json import JsonHandler, runtime_session_id
if os.getenv("DB_HOST"):
    from backend import users, briefs, mail, microsoft, goals, channels, conversations
    from psycopg.errors import UniqueViolation
    from psycopg.types.json import Jsonb


@contextmanager
def runtime_trace(conversation):
    started = time.time()
    epoch, random = f"{int(started):08x}", secrets.token_hex(12)
    parent = secrets.token_hex(8)
    segment = {"name":"personal-assistant-api","id":parent,"trace_id":f"1-{epoch}-{random}",
               "start_time":started,"annotations":{"conversation_id":conversation}}
    try:
        yield {"traceParent":f"00-{epoch}{random}-{parent}-01","baggage":"session.id="+conversation}
    except Exception:
        segment["fault"] = True
        raise
    finally:
        segment["end_time"] = time.time()
        try:
            exporter = boto3.client("xray",config=Config(connect_timeout=2,read_timeout=2,retries={"total_max_attempts":1}))
            result = exporter.put_trace_segments(TraceSegmentDocuments=[json.dumps(segment)])
            if result.get("UnprocessedTraceSegments"):
                logging.warning("X-Ray did not accept the ECS invocation span")
        except Exception as exc:
            logging.warning("ECS trace export failed: %s", type(exc).__name__)


def read_runtime(stream, content_type, on_progress):
    if "text/event-stream" not in content_type:
        return json.load(stream)
    for line in iter(stream.readline, b""):
        if line.startswith(b"data:"):
            frame = json.loads(line[5:])
            if "result" in frame:
                return frame["result"]
            if on_progress:
                on_progress(frame.get("progress", {}))
    raise ConnectionError("Runtime stream ended before the final result")


def invoke(payload, session_id, on_progress=None):
    if os.getenv("DB_HOST") and payload.get("actor"):
        with users.connect() as db:
            account = db.execute("SELECT 1 FROM accounts WHERE id=%s",(payload["actor"],)).fetchone()
            if not account:
                raise ValueError("账号已注销。")
    local_url = os.getenv("LOCAL_RUNTIME_URL")
    release = os.getenv("RUNTIME_RELEASE")
    if release and not local_url:
        payload = {**payload, "conversationId": session_id, "runtimeRelease": release}
        session_id = runtime_session_id(session_id, release)
    if not local_url:
        payload = {**payload, "runtimeId":os.environ["RUNTIME_ARN"].rsplit("/",1)[-1]}
    accept = "text/event-stream" if on_progress else "application/json"
    timeout = 810 if on_progress else 160
    data = json.dumps(payload).encode()
    if local_url:
        req = Request(local_url + "/invocations", data, {"Content-Type": "application/json", "Accept":accept,
                      "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session_id})
        with urlopen(req, timeout=timeout) as res:
            return read_runtime(res, res.headers.get("Content-Type",""), on_progress)
    client = boto3.client("bedrock-agentcore", config=Config(read_timeout=timeout, retries={"total_max_attempts": 1}))
    with runtime_trace(payload.get("conversationId",session_id)) as trace_headers:
        res = client.invoke_agent_runtime(agentRuntimeArn=os.environ["RUNTIME_ARN"],
                  runtimeSessionId=session_id, qualifier="DEFAULT", contentType="application/json",
                  accept=accept, payload=data, **trace_headers)
        with res["response"] as stream:
            return read_runtime(stream, res.get("contentType",""), on_progress)



class Api(JsonHandler):
    def log_request(self, code="-", size="-"):
        self.log_message("%s %s %s",self.command,self.path.split("?")[0],code)

    def channel_callback(self):
        path=self.path.split("?",1)[0]
        if not os.getenv("CHANNEL_SECRET_PREFIX") or path not in {"/api/"+key+"/webhook" for key in channels.NAMES}:
            return False
        channel=path.split("/")[2]
        try:
            size=int(self.headers.get("Content-Length","0"))
            if not 0<=size<=512_000:raise ValueError()
            cfg=channels.config(channel)
            if not cfg:
                self.send_json(503,{"error":"渠道尚未配置。"})
                return True
            ack,message=channels.callback(channel,cfg,self.command,self.path,self.headers,self.rfile.read(size))
            if message:
                with users.connect() as db:channels.ingest(db,channel,channels.app_id(channel,cfg),message)
            if isinstance(ack,dict):self.send_json(200,ack)
            else:
                data=ack.encode()
                self.send_response(200)
                self.send_header("Content-Type","text/plain; charset=utf-8")
                self.send_header("Cache-Control","no-store")
                self.send_header("Content-Length",str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        except channels.InvalidCallback:self.send_json(403,{"error":"回调验证失败。"})
        except ValueError:self.send_json(400,{"error":"无效的回调。"})
        except Exception as exc:
            logging.warning("Channel webhook %s: %s",channel,type(exc).__name__)
            self.send_json(503,{"error":"渠道暂时不可用。"})
        return True

    def do_GET(self):
        if os.getenv("DB_HOST") and self.channel_callback():return
        if os.getenv("DB_HOST") and self.path in ("/api/status","/api/me"):
            with users.connect() as db:
                account=users.actor(db,self.headers)
            return self.send_json(200,{"harness":"deepseek","auth":"account","configured":True,"user":account})
        if self.path == "/health":
            return self.send_json(200, {"status": "ok"})
        if self.path == "/api/status":
            return self.send_json(200, {"harness": "deepseek", "requiresToken": True, "configured": os.getenv("MODEL_CONFIGURED", "1") == "1"})
        self.send_json(404, {})

    def do_POST(self):
        if os.getenv("DB_HOST"):
            try:
                if self.path=="/live/api/job-stream":
                    self.path="/api/job-stream"
                if self.channel_callback():return
                if self.path not in ("/api/login","/api/logout","/api/users","/api/store","/api/calendar","/api/mail","/api/job","/api/job-stream","/api/channel-drafts","/api/conversations","/api/channels","/api/mcp","/api/briefs","/api/goals","/api/activity","/api/routines","/api/assistant","/api/personal"):
                    return self.send_json(404,{})
                return self.account_request()
            except UniqueViolation: return self.send_json(409,{"error":"该记录已存在。"})
            except (ValueError,TypeError,KeyError): return self.send_json(400,{"error":"操作参数无效，请核对后重试。"})
            except Exception as exc:
                logging.warning("Account operation %s failed: %s",self.path,type(exc).__name__)
                return self.send_json(502,{"error":"服务暂时无法完成请求。"})
        if self.path != "/api/assistant":
            return self.send_json(404, {})
        supplied = self.headers.get("X-Assistant-Token", "").encode()
        if not hmac.compare_digest(supplied, os.environ["APP_ACCESS_TOKEN"].encode()):
            return self.send_json(401, {"error": "请填写有效的个人访问令牌。"})
        if os.getenv("MODEL_CONFIGURED") == "0":
            return self.send_json(503, {"error": "服务端尚未配置模型凭证。"})
        try:
            body = self.read_json()
            prior = body.get("sessionId")
            session_id = str(uuid.UUID(prior)) if prior is not None else str(uuid.uuid4())
            if prior is not None and session_id != prior:
                raise ValueError("无效的会话编号。")
        except (ValueError, TypeError, AttributeError):
            return self.send_json(400, {"error": "请求或会话编号无效。"})
        return self.stream_turn(body,session_id)

    def stream_turn(self, body, session_id, account=None):
        # Send whitespace heartbeats while the runtime works. The final body is
        # one JSON value, and the private ALB and CloudFront can keep the request open.
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(personal_turn, body, session_id, account) if account else pool.submit(invoke, body, session_id)
            while not future.done():
                self.wfile.write(b" \n")
                self.wfile.flush()
                concurrent.futures.wait([future], timeout=10)
            try:
                result = future.result()
            except Exception as exc:
                logging.warning("AgentCore invocation failed: %s", type(exc).__name__)
                result = {"error": "AgentCore 调用失败，请检查运行日志和模型凭证。"}
            self.wfile.write(json.dumps(result, ensure_ascii=False).encode())


    def stream_job(self, job_id):
        with users.connect() as db:
            db.autocommit = True
            account = users.actor(db,self.headers)
            if not account:
                return self.send_json(401, {"error":"请先登录。"})

            def snapshot():
                return db.execute("""SELECT status,result,created::text FROM assistant_jobs
                                     WHERE id=%s AND actor=%s""",(job_id,account["id"])).fetchone()

            last = snapshot()
            if not last:
                return self.send_json(404, {"error":"任务不存在。"})
            self.send_response(200)
            self.send_header("Content-Type","text/event-stream")
            self.send_header("Cache-Control","no-store, no-transform")
            self.end_headers()
            deadline = time.monotonic() + 90
            heartbeat = 0
            previous = None
            try:
                while last:
                    now = time.monotonic()
                    if last != previous:
                        self.wfile.write(("data: " + json.dumps(last, ensure_ascii=False) + "\n\n").encode())
                        self.wfile.flush()
                        heartbeat = now + 10
                        previous = last
                    elif now >= heartbeat:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                        heartbeat = now + 10
                    if last["status"] in ("done","failed") or now >= deadline:
                        return
                    time.sleep(0.25)
                    last = snapshot()
            except OSError:
                # A disconnected viewer can resume the same job using its ID.
                pass
            except Exception as exc:
                logging.warning("Job stream interrupted: %s", type(exc).__name__)

    def account_request(self):
        if self.headers.get("X-Personal-Request") != "1":
            return self.send_json(403, {"error":"请从助理页面操作。"})
        body=self.read_json()
        path=self.path
        if path=="/api/login":
            token=users.login(body.get("username"),body.get("password"))
            if not token: return self.send_json(401,{"error":"账号或密码无效，或尝试次数过多。"})
            return self.send_json(200,{"ok":True},{"Set-Cookie":f"{users.COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=604800"})
        if path=="/api/job-stream":
            return self.stream_job(uuid.UUID(body["id"]))
        if path=="/api/mcp":
            with users.connect() as db:
                account=users.actor(db,self.headers)
            if not account:
                return self.send_json(401,{"error":"请先登录。"})
            action=body.get("action")
            if action not in ("mcp.list","mcp.add","mcp.refresh","mcp.configure","mcp.remove"):
                raise ValueError("未知 MCP 操作。")
            actor=account["id"]
            payload={key:body[key] for key in ("id","name","url","token","tools","enabled","revision") if key in body}
            payload.update(action=action,actor=actor)
            sid=uuid.uuid5(uuid.UUID(actor),"personal-library-v3")
            result=invoke(payload,str(sid))
            return self.send_json(400 if result.get("error") else 200,result)
        with users.connect() as db:
            account=users.actor(db,self.headers)
            if not account: return self.send_json(401,{"error":"请先登录。"})
            actor=account["id"]
            if path=="/api/logout":
                db.execute("DELETE FROM logins WHERE token=%s",(users.session_hash(self.headers),))
                db.commit()
                return self.send_json(200,{"ok":True},{"Set-Cookie":f"{users.COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0"})
            if path=="/api/users":
                if not account["admin"]: return self.send_json(403,{"error":"需要管理员账号。"})
                users.add_account(db,body["username"],body["password"])
                db.commit()
                return self.send_json(201,{"ok":True})
            if path=="/api/store":
                kind=body["kind"]
                if kind not in ("preferences","events"): raise ValueError()
                op=body["op"]
                if op=="all": value=users.entries(db,actor,kind)
                elif op=="get":
                    row=db.execute("SELECT value FROM entries WHERE actor=%s AND kind=%s AND key=%s",(actor,kind,body["key"])).fetchone()
                    value=row["value"] if row else None
                elif op=="delete":
                    db.execute("DELETE FROM entries WHERE actor=%s AND kind=%s AND key=%s",(actor,kind,body["key"]))
                    value=True
                elif op in ("add","put"):
                    value=body["value"]
                    if kind=="events":
                        key=str(uuid.UUID(value["id"]))
                        if not value["title"].strip() or len(value["title"])>240 or not isinstance(value["identity"],str):raise ValueError()
                        datetime.fromisoformat(value["date"])
                        for field in ("time","endDate","endTime"):
                            if not isinstance(value.get(field),str):raise ValueError()
                    else: key=str(body["key"])[:128]
                    clause=" ON CONFLICT(actor,kind,key) DO UPDATE SET value=excluded.value" if op=="put" else ""
                    db.execute("INSERT INTO entries VALUES(%s,%s,%s,%s)"+clause,(actor,kind,key,Jsonb(value)))
                else: raise ValueError()
                db.commit()
                return self.send_json(200,{"value":value})
            if path=="/api/calendar":
                event=None
                if body["op"]=="publish":
                    row=db.execute("SELECT value FROM entries WHERE actor=%s AND kind='events' AND key=%s",(actor,body["id"])).fetchone()
                    if not row:raise ValueError("日程不存在。")
                    event=row["value"]
                value=mail.calendars(actor,body["op"],body.get("calendar"),event,body.get("zone","UTC"))
                if event:users.audit(db,actor,{"prompt":"写入 iCloud 日历","reply":event["title"]});db.commit()
                return self.send_json(200,{"value":value})
            if path=="/api/mail":
                op=body["op"]
                if op=="ms-configure":
                    if not account["admin"]:return self.send_json(403,{"error":"需要管理员账号。"})
                    value=microsoft.configure(db,body["clientId"]);db.commit()
                    return self.send_json(200,{"value":value})
                if op in ("ms-start","ms-poll","ms-cancel"):
                    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("mail:"+actor,))
                    value=microsoft.authorize(db,actor,op);db.commit()
                    return self.send_json(409,value) if value.get("error") else self.send_json(200,{"value":value})
                if op in ("connect","disconnect","sync"):
                    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("mail:"+actor,))
                if op=="connect":
                    try:mail.connect(actor,body["provider"],body["address"],body["password"])
                    except ValueError as exc:return self.send_json(400,{"error":str(exc)})
                    except (OSError,mail.imaplib.IMAP4.error):return self.send_json(502,{"error":"邮箱服务商未能完成 IMAP 请求，请稍后重试。"})
                    value={"address":body["address"],"provider":body["provider"]}
                    db.execute("DELETE FROM entries WHERE actor=%s AND kind='mail' AND key='inbox'",(actor,))
                    db.execute("INSERT INTO entries VALUES(%s,'mail','account',%s) ON CONFLICT(actor,kind,key) DO UPDATE SET value=excluded.value",(actor,Jsonb(value)))
                elif op=="disconnect":
                    db.execute("DELETE FROM microsoft_mail_pending WHERE actor=%s",(actor,))
                    sm=boto3.client("secretsmanager")
                    try:sm.delete_secret(SecretId=mail.secret_name(actor),RecoveryWindowInDays=7)
                    except sm.exceptions.ResourceNotFoundException:pass
                    db.execute("DELETE FROM entries WHERE actor=%s AND kind='mail'",(actor,))
                    db.execute("DELETE FROM routines WHERE actor=%s AND on_mail",(actor,))
                    value={"disconnected":True}
                elif op=="sync":
                    if not db.execute("SELECT 1 FROM entries WHERE actor=%s AND kind='mail' AND key='account'",(actor,)).fetchone():
                        return self.send_json(409,{"error":"请先在「邮箱与审批」连接你的邮箱。"})
                    try:value=mail.inbox(actor)
                    except mail.InboxAccessError as exc:return self.send_json(400,{"error":str(exc)})
                    db.execute("INSERT INTO entries VALUES(%s,'mail','inbox',%s) ON CONFLICT(actor,kind,key) DO UPDATE SET value=excluded.value",(actor,Jsonb(value)))
                elif op=="reject":
                    rejected=db.execute("""UPDATE entries SET value=jsonb_set(value,'{status}','"rejected"')
                          WHERE actor=%s AND kind='outbox' AND key=%s AND value->>'status'='draft' RETURNING value""",
                          (actor,body["id"])).fetchone()
                    if not rejected:return self.send_json(409,{"error":"草稿已处理或不存在。"})
                    value=rejected["value"]
                    users.audit(db,actor,{"prompt":"已拒绝邮件草稿","reply":value["subject"]})
                elif op=="send":
                    if not db.execute("SELECT 1 FROM entries WHERE actor=%s AND kind='mail' AND key='account'",(actor,)).fetchone():
                        return self.send_json(409,{"error":"请先连接用于发件的邮箱。"})
                    item=db.execute("SELECT value FROM entries WHERE actor=%s AND kind='outbox' AND key=%s FOR UPDATE",(actor,body["id"])).fetchone()
                    if not item or item["value"]["status"]!="draft": return self.send_json(409,{"error":"草稿已处理或不存在。"})
                    value=item["value"];value["status"]="sending"
                    db.execute("UPDATE entries SET value=%s WHERE actor=%s AND kind='outbox' AND key=%s",(Jsonb(value),actor,body["id"]))
                    db.commit()
                    try:mail.send(actor,value);value["status"]="sent"
                    except Exception:value["status"]="unconfirmed"
                    db.execute("UPDATE entries SET value=%s WHERE actor=%s AND kind='outbox' AND key=%s",(Jsonb(value),actor,body["id"]))
                    users.audit(db,actor,{"prompt":"确认发送邮件","reply":value["status"]+" · "+value["to"]+" · "+value["subject"]})
                elif op=="list":
                    value={"microsoftConfigured":bool(microsoft.app_id(db)),"account":next((r["value"] for r in db.execute("SELECT value FROM entries WHERE actor=%s AND kind='mail' AND key='account'",(actor,))),None),
                           "inbox":next((r["value"] for r in db.execute("SELECT value FROM entries WHERE actor=%s AND kind='mail' AND key='inbox'",(actor,))),[]),
                           "outbox":users.entries(db,actor,"outbox")}
                else: raise ValueError()
                db.commit()
                return self.send_json(200,{"value":value})
            if path=="/api/job":
                job=db.execute("SELECT status,result,created::text FROM assistant_jobs WHERE id=%s AND actor=%s",(uuid.UUID(body["id"]),actor)).fetchone()
                return self.send_json(200,job) if job else self.send_json(404,{"error":"任务不存在。"})
            if path=="/api/channel-drafts":
                result=channels.drafts(db,actor,body)
                db.commit()
                return self.send_json(409 if "error" in result else 200,result)
            if path=="/api/conversations":
                try: result=conversations.handle(db,actor,body)
                except ValueError as exc: return self.send_json(400,{"error":str(exc)})
                db.commit()
                return self.send_json(200,result)
            if path=="/api/channels":
                channel=body.get("channel")
                if channel not in channels.NAMES:raise ValueError()
                op=body.get("op","list")
                if op=="configure":
                    if not account["admin"]:return self.send_json(403,{"error":"需要管理员账号。"})
                    channels.configure(channel,body.get("config"))
                    op="list"
                result=channels.settings(db,actor,channel,op)
                db.commit()
                return self.send_json(200,result)
            if path=="/api/briefs":
                value=briefs.handle(db,actor,body);db.commit()
                return self.send_json(200,value)
            if path=="/api/goals":
                result=goals.change(db,actor,body)
                db.commit()
                return self.send_json(202 if "job" in result else 200,result)
            if path=="/api/activity":
                rows=db.execute("SELECT id,created::text,data FROM activity WHERE actor=%s ORDER BY id DESC LIMIT 40",(actor,)).fetchall()
                return self.send_json(200,{"items":rows})
            if path=="/api/routines":
                op=body.get("op","list")
                if op=="add":
                    zone=str(body["zone"]); ZoneInfo(zone)
                    due=datetime.fromisoformat(body["due"])
                    if not due.tzinfo or not 1<=len(body["prompt"].strip())<=2000 or body["days"] not in (0,1,7):raise ValueError()
                    on_mail=body.get("onMail") is True
                    if on_mail and not db.execute("SELECT 1 FROM entries WHERE actor=%s AND kind='mail' AND key='account'",(actor,)).fetchone():
                        return self.send_json(400,{"error":"请先连接要跟踪的邮箱。"})
                    db.execute("INSERT INTO routines(id,actor,prompt,zone,due,repeat_days,sync_mail,notify_mail,on_mail) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                               (uuid.uuid4(),actor,body["prompt"].strip(),zone,due,body["days"],body.get("syncMail") is True,body.get("notifyMail") is True,on_mail))
                elif op=="remove": db.execute("DELETE FROM routines WHERE actor=%s AND id=%s",(actor,body["id"]))
                elif op!="list":raise ValueError()
                rows=db.execute("SELECT id::text,prompt,due::text,repeat_days,on_mail FROM routines WHERE actor=%s ORDER BY due",(actor,)).fetchall()
                db.commit()
                return self.send_json(200,{"items":rows})
            request_id=None
            if path=="/api/assistant":
                prior=body.get("sessionId")
                if prior:request_id=body.get("requestId")
                sid=users.conversation(db,actor,prior)
                payload={"actor":actor,"prompt":body["prompt"],"timeZone":body.get("timeZone","UTC"),"sessionId":prior,
                         "agenda":users.entries(db,actor,"events")}
                if body.get("attachmentId"):payload["attachmentId"]=str(uuid.UUID(body["attachmentId"]))
                project=db.execute("SELECT project_id::text AS id, model_id FROM conversations WHERE id=%s AND actor=%s",(sid,actor)).fetchone()
                if project and project["model_id"]:payload["modelId"]=project["model_id"]
                if project and project["id"]:payload["projectId"]=project["id"]
            elif path=="/api/personal":
                if body["action"] not in {"agents.list","agents.mentions","agents.generate","agents.save","agents.delete","memory.list","memory.save","memory.update","memory.delete","files.list","files.read","files.upload","files.delete","files.begin","files.part","files.finish","files.chunk","files.search","extensions.list","extensions.detail","extensions.change","projects.list","projects.get","projects.source","projects.create","projects.edit","projects.restore"}:raise ValueError()
                payload={k:body[k] for k in ("action","definition","text","id","title","content","binary","index","size","sha256","op","description","defaults","category","instructions","fileIds","fileId","version","expected") if k in body}
                payload["actor"]=actor
                session_name = "personal-library-v3"
                if body["action"] == "agents.generate":
                    session_name = "agent-generator-" + str(uuid.UUID(body["id"]))
                sid=str(uuid.uuid5(uuid.UUID(actor),session_name))
            else: return self.send_json(404,{})
            job=uuid.UUID(str(request_id)) if request_id else uuid.uuid4()
            inserted=db.execute("INSERT INTO assistant_jobs(id,actor,sid,payload) VALUES(%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING",
                                (job,actor,sid,Jsonb(payload)))
            if not inserted.rowcount and not db.execute(
                    "SELECT 1 FROM assistant_jobs WHERE id=%s AND actor=%s AND sid=%s AND payload->>'prompt'=%s",
                    (job,actor,sid,payload.get("prompt"))).fetchone():
                return self.send_json(409,{"error":"提交编号已被使用，请重新提交。"})
            db.commit()
        return self.send_json(202,{"job":str(job)})


stopping = threading.Event()


def job_progress(job_id):
    state = {"stage":"starting", "calls":0}
    def update(event):
        if event.get("stage") == "tool":
            state.pop("toolLabel",None)
        state.update(event)
        if event.get("stage") == "tool":
            state["calls"] += 1
        state["updated"] = int(time.time())
        try:
            with users.connect() as db:
                db.execute("UPDATE assistant_jobs SET result=%s WHERE id=%s AND status='running'",
                           (Jsonb({"progress":state}),job_id))
        except Exception as exc:
            logging.warning("Job progress update: %s",type(exc).__name__)
    return update


def jobs():
    next_cleanup=0
    while not stopping.is_set():
        try:
            with users.connect() as db:
                if time.monotonic()>=next_cleanup:
                    db.execute("""DELETE FROM assistant_jobs WHERE payload ? 'action' AND status IN ('failed','done')
                                  AND (payload->>'action'!='conversation.purge' OR status='done') AND started<now()-interval '15 minutes'""")
                    db.execute("""UPDATE assistant_jobs SET status='queued' WHERE status='failed'
                                  AND payload->>'action'='conversation.purge' AND started<now()-interval '1 minute'""")
                    next_cleanup=time.monotonic()+60
                db.execute("""UPDATE assistant_jobs SET status='failed',result='{"error":"任务中断，请重试。"}'::jsonb
                              WHERE status='running' AND coalesce(to_timestamp((result->'progress'->>'updated')::double precision),started)
                                    <now()-interval '6 minutes'""")
                row=db.execute("""SELECT * FROM assistant_jobs j WHERE status='queued' AND NOT EXISTS (
                                 SELECT 1 FROM assistant_jobs earlier WHERE earlier.sid=j.sid AND earlier.status IN ('queued','running')
                                 AND (earlier.created,earlier.id)<(j.created,j.id)) ORDER BY created,id
                                LIMIT 1 FOR UPDATE SKIP LOCKED""").fetchone()
                if row: db.execute("UPDATE assistant_jobs SET status='running',started=now() WHERE id=%s",(row["id"],))
            if row:
                actor=str(row["actor"])
                try:
                    if "prompt" in row["payload"]:
                        with users.connect() as db:
                            payload=row["payload"]
                            # Goal prompts include application instructions and prior assistant output.
                            if payload.get("goalId"):
                                payload["background"]=True
                            if payload.get("channel") and not db.execute("SELECT 1 FROM channel_links WHERE actor=%s AND sid=%s AND channel=%s",(actor,row["sid"],payload["channel"])).fetchone():
                                raise ValueError("消息渠道已断开")
                            if payload.get("channel") and "modelId" not in payload:
                                thread = db.execute("SELECT model_id FROM conversations WHERE id=%s AND actor=%s",
                                                    (row["sid"],actor)).fetchone()
                                if thread and thread["model_id"]:
                                    payload["modelId"] = thread["model_id"]
                            prior=db.execute("""SELECT 1 FROM activity WHERE actor=%s AND data->>'sessionId'=%s AND data ? 'reply'
                                                UNION ALL SELECT 1 FROM assistant_jobs WHERE actor=%s AND sid=%s AND status='done' AND payload ? 'prompt' LIMIT 1""",
                                             (actor,str(row["sid"]),actor,row["sid"])).fetchone()
                            payload["sessionId"]=str(row["sid"]) if prior else None
                            snapshot=db.execute("SELECT value FROM entries WHERE actor=%s AND kind='mail' AND key='inbox'",(actor,)).fetchone()
                            payload["inbox"]=snapshot["value"] if snapshot else []
                    progress=job_progress(row["id"]) if "prompt" in row["payload"] else None
                    result=invoke(row["payload"],str(row["sid"]),progress)
                except Exception as exc:
                    logging.warning("Invoke: %s",getattr(exc,"response",{}).get("Error",{}).get("Message",type(exc).__name__))
                    result={"error":"助理未能完成请求，请重试。"}
                with users.connect() as db:
                    finished=db.execute("""UPDATE assistant_jobs SET status=%s,result=%s,
                               payload=payload-'binary'-'content'-'text'-'inbox' WHERE id=%s AND status='running'""",
                               ("failed" if result.get("error") else "done",Jsonb(result),row["id"]))
                    if not finished.rowcount:continue
                    channels.save_drafts(db,actor,result)
                    for draft in result.get("emails",[]):
                        db.execute("INSERT INTO entries VALUES(%s,'outbox',%s,%s) ON CONFLICT DO NOTHING",
                                   (actor,draft["id"],Jsonb({**draft,"status":"draft"})))
                    if "goalStep" in row["payload"]:
                        goals.checkpoint(db,actor,row["payload"],row["id"],result)
                    elif row["payload"].get("goalId") and not result.get("error"):
                        db.execute("""UPDATE entries SET value=value || %s
                                   WHERE actor=%s AND kind='goals' AND key=%s""",
                                   (Jsonb({"review":result["reply"],"sessionId":str(row["sid"])}),actor,row["payload"]["goalId"]))
                    if "prompt" in row["payload"] and not result.get("error"):
                        users.audit(db,actor,{"prompt":row["payload"]["prompt"],**result})
                    if row["payload"].get("channel"):
                        db.execute("INSERT INTO channel_deliveries(job) VALUES(%s) ON CONFLICT DO NOTHING",(row["id"],))
                continue
        except Exception as exc: logging.warning("Job worker: %s",type(exc).__name__)
        stopping.wait(1)


def channel_replies():
    while not stopping.is_set():
        try:
            if channels.deliver_one():continue
        except Exception as exc:logging.warning("Channel delivery: %s",type(exc).__name__)
        stopping.wait(2)


def personal_turn(body,sid,account):
    result=invoke(body,sid)
    if not result.get("error"):
        with users.connect() as db:
            users.audit(db,account["id"],{"sessionId":sid,"prompt":body["prompt"],"reply":result["reply"],
                                          "tools":result["tools"],"drafts":result["drafts"]})
    return result


def schedules():
    while not stopping.is_set():
        try:
            with users.connect() as db:
                job=db.execute("SELECT * FROM routines WHERE due<=now() AND (lease_until IS NULL OR lease_until<now()) ORDER BY due LIMIT 1 FOR UPDATE SKIP LOCKED").fetchone()
                if job:
                    lease=uuid.uuid4()
                    db.execute("UPDATE routines SET lease=%s,lease_until=now()+interval '5 minutes' WHERE id=%s",(lease,job["id"]))
                    actor=str(job["actor"])
                    sid=users.conversation(db,actor,None)
                    payload={"prompt":job["prompt"],"background":True,"actor":actor,"timeZone":job["zone"],"agenda":users.entries(db,actor,"events")}
            if job:
                mark=job["mail_marker"]
                try:
                    if job["on_mail"]:
                        messages=mail.inbox(actor)
                        current=messages[0]["marker"] if messages else ""
                        if mark is None or current==mark or not messages:
                            with users.connect() as db:
                                db.execute("""UPDATE routines SET due=now()+interval '5 minutes',mail_marker=%s,lease=NULL,lease_until=NULL
                                              WHERE id=%s AND lease=%s""",(current,job["id"],lease))
                            continue
                        fresh=[]
                        for message in messages:
                            if message["marker"]==mark:break
                            fresh.append(message)
                        payload["inbox"]=fresh
                        mark=current
                    elif job["sync_mail"]: payload["inbox"]=mail.inbox(actor)
                    result=invoke(payload,sid)
                except Exception: result={"error":"定时任务调用失败。请检查邮箱连接或稍后重试。"}
                with users.connect() as db:
                    owned=db.execute("SELECT id FROM routines WHERE id=%s AND lease=%s FOR UPDATE",(job["id"],lease)).fetchone()
                    if owned:
                        channels.save_drafts(db,actor,result)
                        for draft in result.get("emails",[]):
                            db.execute("INSERT INTO entries VALUES(%s,'outbox',%s,%s) ON CONFLICT DO NOTHING",
                                       (actor,draft["id"],Jsonb({**draft,"status":"draft"})))
                        users.audit(db,actor,{"routine":job["prompt"],"sessionId":sid,**result})
                        if job["on_mail"]:
                            db.execute("""UPDATE routines SET due=now()+interval '5 minutes',mail_marker=%s,lease=NULL,lease_until=NULL WHERE id=%s""",
                                       (mark,job["id"]))
                        elif job["repeat_days"]:
                            db.execute("UPDATE routines SET due=((due AT TIME ZONE zone)+((greatest(0,(now() AT TIME ZONE zone)::date-(due AT TIME ZONE zone)::date)/repeat_days+1)*repeat_days)*interval '1 day') AT TIME ZONE zone, lease=NULL,lease_until=NULL WHERE id=%s",(job["id"],))
                        else: db.execute("DELETE FROM routines WHERE id=%s",(job["id"],))
                if owned and job["notify_mail"]:
                    try:
                        address=mail.get(actor)["address"]
                        mail.send(actor,{"to":address,"id":sid,"subject":"个人助理 · 后台任务结果",
                                         "body":job["prompt"]+"\n\n"+(result.get("reply") or result.get("error",""))})
                    except Exception:
                        with users.connect() as db:users.audit(db,actor,{"routine":job["prompt"],"error":"邮件通知投递未确认，可在活动记录中查看任务结果。"})

        except Exception as exc: logging.warning("Routine worker: %s",type(exc).__name__)
        stopping.wait(10)


if __name__ == "__main__":
    server=ThreadingHTTPServer((os.getenv("BIND_ADDRESS","127.0.0.1"),int(os.getenv("PORT","8081"))),Api)
    workers=[]
    if os.getenv("DB_HOST"):
        workers=[threading.Thread(target=target,daemon=True) for target in (schedules,jobs,jobs,channel_replies)]
        workers.append(threading.Thread(target=briefs.deliver_scheduled,args=(stopping,),daemon=True))
        for worker in workers:worker.start()
    elif not os.environ.get("APP_ACCESS_TOKEN"):
        raise SystemExit("APP_ACCESS_TOKEN is required")

    def shutdown(signum,frame):
        stopping.set()
        threading.Thread(target=server.shutdown,daemon=True).start()

    signal.signal(signal.SIGTERM,shutdown)
    try:
        server.serve_forever()
    finally:
        stopping.set()
        server.server_close()
        # Fargate provides a 120-second stop timeout. Let accepted jobs commit first.
        deadline=time.monotonic()+115
        for worker in workers:worker.join(max(0,deadline-time.monotonic()))
