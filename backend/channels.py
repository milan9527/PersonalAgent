"""Official WeChat, WeCom and Feishu private-message adapters."""
import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import threading
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree.ElementTree import ParseError

import boto3
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from psycopg.types.json import Jsonb
from backend import users

NAMES = {"wechat":"微信服务号", "wecom":"企业微信", "feishu":"飞书"}
FIELDS = {"wechat":("appId","appSecret","token","aesKey"),
          "wecom":("corpId","agentId","appSecret","token","aesKey"),
          "feishu":("appId","appSecret","verificationToken","encryptKey")}
token_lock = threading.Lock()
tokens = {}


class InvalidCallback(ValueError):
    pass


def secret_name(channel):
    if channel not in NAMES:
        raise ValueError("未知消息渠道")
    return os.environ["CHANNEL_SECRET_PREFIX"]+"/"+channel


def config(channel):
    value = boto3.client("secretsmanager").get_secret_value(SecretId=secret_name(channel))["SecretString"]
    data = json.loads(value)
    return data if all(data.get(field) for field in FIELDS[channel]) else None


def configure(channel, values):
    name = secret_name(channel)
    if not isinstance(values,dict):
        raise ValueError("请填写平台配置")
    cleaned = {k:str(values.get(k,"")).strip() for k in FIELDS[channel]}
    if any(not 1 <= len(v) <= 512 or v != values.get(k) or not v.isascii() for k,v in cleaned.items()):
        raise ValueError("请填写全部平台凭据")
    if channel != "feishu":
        if not re.fullmatch(r"[A-Za-z0-9+/]{43}",cleaned["aesKey"]):
            raise ValueError("EncodingAESKey 应为 43 个字符")
        if channel=="wecom" and not re.fullmatch(r"[0-9]{1,18}",cleaned["agentId"]):
            raise ValueError("AgentId 应为数字")
    boto3.client("secretsmanager").put_secret_value(SecretId=name,SecretString=json.dumps(cleaned))


def app_id(channel,cfg):
    return cfg["corpId"]+"/"+cfg["agentId"] if channel=="wecom" else cfg["appId"]


def settings(db, actor, channel, op):
    cfg = config(channel)
    identity = app_id(channel,cfg) if cfg else ""
    args=(actor,channel)
    if op=="disconnect":
        db.execute("DELETE FROM channel_links WHERE actor=%s AND channel=%s",args)
        db.execute("DELETE FROM channel_codes WHERE actor=%s AND channel=%s",args)
    row=db.execute("SELECT app FROM channel_links WHERE actor=%s AND channel=%s",args).fetchone()
    state={"channel":channel,"configured":bool(cfg),"connected":bool(row and row["app"]==identity)}
    if op in ("list","disconnect"):
        return state
    if op!="link" or not cfg or state["connected"]:
        raise ValueError("请先完成平台配置并检查绑定状态")
    code=secrets.token_hex(10)
    db.execute("""INSERT INTO channel_codes(actor,channel,app,digest,expires) VALUES(%s,%s,%s,%s,now()+interval '10 minutes')
        ON CONFLICT(actor,channel) DO UPDATE SET app=excluded.app,digest=excluded.digest,expires=excluded.expires""",
        (*args,identity,hashlib.sha256(code.encode()).hexdigest()))
    return {**state,"code":code}


def aes(crypt_key, iv, ciphertext, block):
    decryptor=Cipher(algorithms.AES(crypt_key),modes.CBC(iv)).decryptor()
    padded=decryptor.update(ciphertext)+decryptor.finalize()
    n=padded[-1] if padded else 0
    if not 1<=n<=block or padded[-n:]!=bytes([n])*n:
        raise InvalidCallback()
    return padded[:-n]


def equal(actual,expected):
    return isinstance(actual,str) and isinstance(expected,str) and hmac.compare_digest(actual.encode(),expected.encode())


def recent(timestamp):
    return isinstance(timestamp,str) and re.fullmatch(r"[0-9]{10}",timestamp) and abs(time.time()-int(timestamp)) < 300


def wx_verify(cfg,query,encrypted=None):
    ts,nonce=query.get("timestamp",""),query.get("nonce","")
    if not recent(ts) or not nonce:raise InvalidCallback()
    parts=[cfg["token"],ts,nonce]
    if encrypted is not None:parts.append(encrypted)
    digest=hashlib.sha1("".join(sorted(parts)).encode()).hexdigest()
    if not equal(query.get("msg_signature" if encrypted is not None else "signature"),digest):
        raise InvalidCallback()


def wx_decrypt(cfg,encoded):
    key=base64.b64decode(cfg["aesKey"]+"=",validate=True)
    msg=aes(key,key[:16],base64.b64decode(encoded,validate=True),32)
    if len(msg)<20:raise InvalidCallback()
    n=struct.unpack(">I",msg[16:20])[0]
    if n>len(msg)-20 or msg[20+n:]!=(cfg.get("corpId") or cfg["appId"]).encode():raise InvalidCallback()
    return msg[20:20+n]


def callback(channel,cfg,method,path,headers,raw):
    """Return a platform acknowledgement and an optional verified private text message."""
    query={k:v[0] for k,v in parse_qs(urlsplit(path).query).items() if len(v)==1}
    if not cfg:raise InvalidCallback()
    try:
        if channel=="feishu":
            if method!="POST":raise InvalidCallback()
            body=json.loads(raw)
            key=cfg["encryptKey"].encode()
            buf=base64.b64decode(body["encrypt"],validate=True)
            event=json.loads(aes(hashlib.sha256(key).digest(),buf[:16],buf[16:],16))
            if event.get("type")=="url_verification":
                if not equal(event.get("token"),cfg["verificationToken"]):raise InvalidCallback()
                return {"challenge":event["challenge"]},None
            ts,nonce=headers.get("X-Lark-Request-Timestamp",""),headers.get("X-Lark-Request-Nonce","")
            digest=hashlib.sha256((ts+nonce).encode()+key+raw).hexdigest()
            if not recent(ts) or not nonce or not equal(headers.get("X-Lark-Signature"),digest):raise InvalidCallback()
            head=event["header"]
            if not equal(head.get("token"),cfg["verificationToken"]) or not equal(head.get("app_id"),cfg["appId"]):raise InvalidCallback()
            if head.get("event_type")!="im.message.receive_v1":return {},None
            msg,sender=event["event"]["message"],event["event"]["sender"]
            if msg.get("chat_type")!="p2p" or msg.get("message_type")!="text" or sender.get("sender_type")!="user":return {},None
            return {},(sender["sender_id"]["open_id"],msg["message_id"],json.loads(msg["content"])["text"])
        if method=="GET":
            echo=query["echostr"]
            if channel=="wecom":
                wx_verify(cfg,query,echo)
                return wx_decrypt(cfg,echo).decode(),None
            wx_verify(cfg,query)
            return echo,None
        enc=fromstring(raw).findtext("Encrypt")
        if not enc:raise InvalidCallback()
        wx_verify(cfg,query,enc)
        msg=fromstring(wx_decrypt(cfg,enc))
        if channel=="wecom" and msg.findtext("AgentID")!=cfg["agentId"]:raise InvalidCallback()
        if msg.findtext("MsgType")!="text":return "success",None
        return "success",(msg.findtext("FromUserName"),msg.findtext("MsgId"),msg.findtext("Content"))
    except (ValueError,KeyError,TypeError,AttributeError,IndexError,ParseError,DefusedXmlException,binascii.Error) as exc:
        raise InvalidCallback() from exc


def ingest(db,channel,app,message):
    sender,mid,text=message
    if not all(isinstance(v,str) and 0<len(v)<=300 for v in (sender,mid)) or not isinstance(text,str) or not 0<len(text.strip())<=10000:
        return
    text=text.strip()
    binding=re.fullmatch(r"(?:连接|绑定|LINK)\s+([0-9a-f]{20})",text,re.I)
    if binding:
        digest=hashlib.sha256(binding[1].lower().encode()).hexdigest()
        code=db.execute("SELECT actor FROM channel_codes WHERE channel=%s AND app=%s AND digest=%s AND expires>now() FOR UPDATE",(channel,app,digest)).fetchone()
        if code:
            actor=code["actor"]
            # Retain a valid code when this sender is already bound to another account.
            if db.execute("SELECT 1 FROM channel_links WHERE channel=%s AND app=%s AND sender=%s",(channel,app,sender)).fetchone():return
            db.execute("DELETE FROM channel_links WHERE actor=%s AND channel=%s AND app<>%s",(actor,channel,app))
            sid=users.conversation(db,str(actor),None)
            link=db.execute("""INSERT INTO channel_links(actor,channel,app,sender,sid) VALUES(%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING RETURNING actor""",(actor,channel,app,sender,sid)).fetchone()
            if link:db.execute("DELETE FROM channel_codes WHERE digest=%s",(digest,))
            else:db.execute("DELETE FROM conversations WHERE id=%s",(sid,))
        return
    link=db.execute("SELECT actor::text,sid::text FROM channel_links WHERE channel=%s AND app=%s AND sender=%s FOR UPDATE",(channel,app,sender)).fetchone()
    if not link:return
    actor,sid=link["actor"],link["sid"]
    key=hashlib.sha256(json.dumps([channel,app,mid]).encode()).hexdigest()
    if not db.execute("""INSERT INTO channel_events(digest,actor) VALUES(%s,%s)
            ON CONFLICT DO NOTHING RETURNING digest""",(key,actor)).fetchone():return
    job=uuid.uuid4()
    data={"actor":actor,"prompt":text,"timeZone":"Asia/Shanghai","agenda":users.entries(db,actor,"events"),
          "channel":channel,"sessionId":None}
    db.execute("INSERT INTO assistant_jobs(id,actor,sid,payload) VALUES(%s,%s,%s,%s)",(job,actor,sid,Jsonb(data)))


def request_json(url,body=None,token=None):
    headers={"Content-Type":"application/json"}
    if token:headers["Authorization"]="Bearer "+token
    req=Request(url,None if body is None else json.dumps(body,ensure_ascii=False).encode(),headers)
    with urlopen(req,timeout=8) as response:return json.load(response)


def access_token(channel,cfg,refresh=False):
    key=(channel,app_id(channel,cfg),hashlib.sha256(cfg['appSecret'].encode()).digest())
    with token_lock:
        cached=tokens.get(key)
        if cached and cached[1]>time.monotonic() and not refresh:return cached[0]
        if channel=="wechat":
            r=request_json("https://api.weixin.qq.com/cgi-bin/stable_token",{"grant_type":"client_credential","appid":cfg["appId"],"secret":cfg["appSecret"],"force_refresh":refresh})
        elif channel=="wecom":
            r=request_json("https://qyapi.weixin.qq.com/cgi-bin/gettoken?"+urlencode({"corpid":cfg["corpId"],"corpsecret":cfg["appSecret"]}))
        else:
            r=request_json("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",{"app_id":cfg["appId"],"app_secret":cfg["appSecret"]})
        token=r.get("tenant_access_token") or r.get("access_token")
        if not token:raise RuntimeError("平台未签发访问令牌")
        tokens[key]=(token,time.monotonic()+max(0,int(r.get("expire") or r.get("expires_in") or 7200)-120))
        return token


def reply(channel,cfg,sender,job,result):
    text=result.get("reply") or result.get("error") or "任务已完成。"
    if result.get("drafts") or result.get("emails") or result.get("messages"):text+="\n请在个人助理网页核对草稿。"
    limit=12000 if channel=="feishu" else 2000
    if len(text.encode())>limit:text=text.encode()[:limit-80].decode("utf8","ignore")+"…\n完整回复请见网页活动记录。"
    for refresh in (False,True):
        token=access_token(channel,cfg,refresh)
        if channel=="feishu":
            r=request_json("https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id",{
                "receive_id":sender,"msg_type":"text","content":json.dumps({"text":text},ensure_ascii=False),"uuid":str(job)},token)
            if r.get("code")==0:return
            if r.get("code") in (99991663,99991668):continue
        else:
            if channel=="wecom":
                url="https://qyapi.weixin.qq.com/cgi-bin/message/send"
                data={"agentid":int(cfg["agentId"]),"enable_duplicate_check":1}
            else:
                url="https://api.weixin.qq.com/cgi-bin/message/custom/send"
                data={}
            r=request_json(url+"?"+urlencode({"access_token":token}),{**data,"touser":sender,"msgtype":"text","text":{"content":text}})
            if r.get("errcode")==0 and not r.get("invaliduser"):return
            if r.get("errcode") in (40014,42001):continue
        break
    raise RuntimeError("平台未确认投递")


def save_drafts(db,actor,result):
    for draft in result.get("messages",[]):
        if draft.get("channel") not in NAMES:continue
        db.execute("INSERT INTO entries VALUES(%s,'channel-draft',%s,%s) ON CONFLICT DO NOTHING",
                   (actor,draft["id"],Jsonb({**draft,"status":"draft"})))


def drafts(db,actor,body):
    op=body.get("op","list")
    if op=="list":
        rows=db.execute("""SELECT e.value, d.status AS delivery FROM entries e
            LEFT JOIN channel_deliveries d ON d.job::text=e.key
            WHERE e.actor=%s AND e.kind='channel-draft' AND e.value->>'channel'=ANY(%s) ORDER BY e.value->>'id'""",(actor,list(NAMES))).fetchall()
        return {"items":[{**r["value"],"status":r["delivery"] or r["value"]["status"]} for r in rows]}
    key=str(uuid.UUID(body["id"]))
    row=db.execute("SELECT value FROM entries WHERE actor=%s AND kind='channel-draft' AND key=%s FOR UPDATE",(actor,key)).fetchone()
    if not row or row["value"]["status"]!="draft":return {"error":"此草稿已处理或不存在。"}
    draft=row["value"]
    if op=="reject":
        draft["status"]="rejected"
    elif op=="approve":
        channel=draft["channel"]
        if channel not in NAMES:return {"error":"该渠道已下线。"}
        link=db.execute("SELECT sid,app FROM channel_links WHERE actor=%s AND channel=%s FOR SHARE",(actor,channel)).fetchone()
        cfg=config(channel) if link else None
        if link and (not cfg or app_id(channel,cfg)!=link["app"]):link=None
        if not link:return {"error":"请先在「应用连接」绑定你自己的该应用，再确认发送。"}
        db.execute("""INSERT INTO assistant_jobs(id,actor,sid,payload,status,result) VALUES(%s,%s,%s,%s,'done',%s)""",
                   (key,actor,link["sid"],Jsonb({"channel":channel}),Jsonb({"reply":draft["body"]})))
        db.execute("INSERT INTO channel_deliveries(job) VALUES(%s)",(key,))
        draft["status"]="pending"
    else:raise ValueError()
    db.execute("UPDATE entries SET value=%s WHERE actor=%s AND kind='channel-draft' AND key=%s",(Jsonb(draft),actor,key))
    return {"draft":draft}


def deliver_one():
    # Claim before calling an external API. A worker loss after send has an ambiguous outcome.
    with users.connect() as db:
        stale=db.execute("UPDATE channel_deliveries SET status='unconfirmed' WHERE status='sending' AND started<now()-interval '3 minutes' RETURNING job").fetchall()
        for entry in stale:
            actor=db.execute("SELECT actor FROM assistant_jobs WHERE id=%s",(entry["job"],)).fetchone()
            if actor:users.audit(db,str(actor["actor"]),{"prompt":"渠道回复投递","reply":"投递中断，完整回复已保存在活动记录。"})
        row=db.execute("""SELECT d.job,j.actor,j.sid,j.payload->>'channel' AS channel,j.result FROM channel_deliveries d
            JOIN assistant_jobs j ON j.id=d.job WHERE d.status='pending' ORDER BY j.created LIMIT 1 FOR UPDATE OF d SKIP LOCKED""").fetchone()
        if not row:return False
        db.execute("UPDATE channel_deliveries SET status='sending',started=now() WHERE job=%s",(row["job"],))
    with users.connect() as db:
        channel=row["channel"]
        link=db.execute("SELECT app,sender FROM channel_links WHERE channel=%s AND actor=%s AND sid=%s FOR SHARE",
                        (channel,row["actor"],row["sid"])).fetchone() if channel in NAMES else None
        status="revoked"
        if link:
            try:
                cfg=config(channel)
                if cfg and app_id(channel,cfg)==link["app"]:
                    reply(channel,cfg,link["sender"],row["job"],row["result"])
                    status="sent"
            except Exception:
                status="unconfirmed"
                users.audit(db,str(row["actor"]),{"prompt":NAMES.get(channel,"应用")+"消息投递","reply":"平台未确认投递，可在活动记录查看助理回复。"})
        db.execute("UPDATE channel_deliveries SET status=%s WHERE job=%s",(status,row["job"]))
        return True
