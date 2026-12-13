"""Delegated Microsoft Graph mail for personal Hotmail, Outlook and Live accounts."""
import json
import uuid
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from psycopg.types.json import Jsonb

AUTH="https://login.microsoftonline.com/consumers/oauth2/v2.0/"
GRAPH="https://graph.microsoft.com/v1.0"
SCOPE="offline_access User.Read Mail.Read Mail.Send"


def token_request(action, fields):
    req=Request(AUTH+action,urlencode(fields).encode(),{"Content-Type":"application/x-www-form-urlencoded"})
    try:
        with urlopen(req,timeout=12) as response:return json.load(response)
    except HTTPError as exc:
        if exc.code in (400,401):return json.load(exc)
        raise


def graph(token,path,data=None):
    headers={"Authorization":"Bearer "+token,"Accept":"application/json","Prefer":'outlook.body-content-type="text"'}
    payload=None
    if data is not None:
        headers["Content-Type"]="application/json"
        payload=json.dumps(data).encode()
    with urlopen(Request(GRAPH+path,payload,headers),timeout=14) as response:
        raw=response.read(800000)
        return json.loads(raw) if raw else {}


def app_id(db):
    row=db.execute("SELECT client_id::text FROM microsoft_mail_app WHERE singleton").fetchone()
    return row["client_id"] if row else None


def configure(db,client):
    client=str(uuid.UUID(client))
    db.execute("""INSERT INTO microsoft_mail_app VALUES(true,%s)
                  ON CONFLICT(singleton) DO UPDATE SET client_id=excluded.client_id""",(client,))
    return {"configured":True}


def authorize(db,actor,op):
    from backend import mail
    if op=="ms-start":
        client=app_id(db)
        if not client:return {"error":"请管理员先登记支持个人 Microsoft 账号的应用客户端 ID。"}
        data=token_request("devicecode",{"client_id":client,"scope":SCOPE})
        if "device_code" not in data:return {"error":"Microsoft 未接受该应用。请检查个人账号和公共客户端流程设置。"}
        interval=max(5,int(data.get("interval",5)))
        db.execute("""INSERT INTO microsoft_mail_pending(actor,client_id,device_code,expires,next_poll,poll_seconds)
            VALUES(%s,%s,%s,now()+%s*interval '1 second',now()+%s*interval '1 second',%s)
            ON CONFLICT(actor) DO UPDATE SET client_id=excluded.client_id,device_code=excluded.device_code,
              expires=excluded.expires,next_poll=excluded.next_poll,poll_seconds=excluded.poll_seconds""",
            (actor,client,data["device_code"],int(data["expires_in"]),interval,interval))
        return {"userCode":data["user_code"],"url":data["verification_uri"],"interval":interval}
    if op=="ms-cancel":
        db.execute("DELETE FROM microsoft_mail_pending WHERE actor=%s",(actor,));return {"cancelled":True}
    pending=db.execute("""SELECT *,expires<=now() AS expired,next_poll>now() AS early
                             FROM microsoft_mail_pending WHERE actor=%s FOR UPDATE""",(actor,)).fetchone()
    if not pending or pending["expired"]:
        db.execute("DELETE FROM microsoft_mail_pending WHERE actor=%s",(actor,));return {"error":"授权已过期，请重新连接。"}
    delay=pending["poll_seconds"]
    if pending["early"]:return {"pending":True,"interval":delay}
    client=str(pending["client_id"])
    data=token_request("token",{"grant_type":"urn:ietf:params:oauth:grant-type:device_code","client_id":client,"device_code":pending["device_code"]})
    if data.get("error") in ("authorization_pending","slow_down"):
        if data["error"]=="slow_down":delay+=5
        db.execute("UPDATE microsoft_mail_pending SET next_poll=now()+%s*interval '1 second',poll_seconds=%s WHERE actor=%s",(delay,delay,actor))
        return {"pending":True,"interval":delay}
    db.execute("DELETE FROM microsoft_mail_pending WHERE actor=%s",(actor,))
    if not data.get("refresh_token") or not data.get("access_token"):return {"error":"授权已取消或过期，可重新连接。"}
    profile=graph(data["access_token"],"/me?$select=mail,userPrincipalName")
    address=profile.get("mail") or profile["userPrincipalName"]
    public={"provider":"microsoft","address":address}
    mail.store_secret(actor,{**public,"client_id":client,"refresh_token":data["refresh_token"]})
    db.execute("DELETE FROM entries WHERE actor=%s AND kind='mail' AND key='inbox'",(actor,))
    db.execute("""INSERT INTO entries VALUES(%s,'mail','account',%s) ON CONFLICT(actor,kind,key)
                  DO UPDATE SET value=excluded.value""",(actor,Jsonb(public)))
    return public


def access_token(actor):
    from backend import mail, users
    with users.connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("ms-token:"+actor,))
        account=mail.get(actor)
        if account.get("provider")!="microsoft":raise ValueError("此邮箱连接已变更。")
        data=token_request("token",{"grant_type":"refresh_token","client_id":account["client_id"],"refresh_token":account["refresh_token"],"scope":SCOPE})
        if not data.get("access_token"):raise ValueError("Microsoft 邮箱授权已失效，请重新连接。")
        if data.get("refresh_token") and data["refresh_token"]!=account["refresh_token"]:
            mail.store_secret(actor,{**account,"refresh_token":data["refresh_token"]})
        return data["access_token"]


def inbox(actor):
    query=urlencode({"$top":8,"$orderby":"receivedDateTime desc","$select":"id,internetMessageId,subject,from,receivedDateTime,bodyPreview"})
    data=graph(access_token(actor),"/me/mailFolders/inbox/messages?"+query)
    return [{"marker":m.get("internetMessageId") or m["id"],"subject":m.get("subject","")[:300],
             "from":m.get("from",{}).get("emailAddress",{}).get("address",""),"date":m["receivedDateTime"],
             "body":m.get("bodyPreview","")[:2200]} for m in data.get("value",[])]


def send(actor,draft):
    graph(access_token(actor),"/me/sendMail",{"message":{"subject":draft["subject"],"body":{"contentType":"Text","content":draft["body"]},
        "toRecipients":[{"emailAddress":{"address":draft["to"]}}]},"saveToSentItems":True})
