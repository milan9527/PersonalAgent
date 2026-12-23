"""PostgreSQL accounts, revocable sessions, and account-scoped assistant state."""
import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
from datetime import datetime, timezone
from http.cookies import SimpleCookie

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

COOKIE = "__Host-personal_session"
SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(id uuid PRIMARY KEY, username text UNIQUE NOT NULL, password text NOT NULL, admin boolean NOT NULL DEFAULT false);
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS cognito_sub text;
CREATE UNIQUE INDEX IF NOT EXISTS accounts_cognito_sub ON accounts(cognito_sub) WHERE cognito_sub IS NOT NULL;
CREATE TABLE IF NOT EXISTS brief_settings(actor uuid PRIMARY KEY REFERENCES accounts ON DELETE CASCADE,prefs jsonb NOT NULL,due timestamptz);
CREATE INDEX IF NOT EXISTS brief_due ON brief_settings(due) WHERE due IS NOT NULL;
CREATE TABLE IF NOT EXISTS daily_briefs(actor uuid REFERENCES accounts ON DELETE CASCADE,day date,value jsonb NOT NULL,PRIMARY KEY(actor,day));
DROP TABLE IF EXISTS whatsapp_codes,whatsapp_links;
CREATE TABLE IF NOT EXISTS microsoft_mail_app(singleton boolean PRIMARY KEY CHECK(singleton),client_id uuid NOT NULL);
CREATE TABLE IF NOT EXISTS microsoft_mail_pending(actor uuid PRIMARY KEY REFERENCES accounts ON DELETE CASCADE,client_id uuid NOT NULL,
    device_code text NOT NULL,expires timestamptz NOT NULL,next_poll timestamptz NOT NULL,poll_seconds int NOT NULL);
CREATE TABLE IF NOT EXISTS logins(token text PRIMARY KEY, actor uuid NOT NULL REFERENCES accounts ON DELETE CASCADE, expires timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS attempts(name text PRIMARY KEY, count int NOT NULL, since timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS conversations(id uuid PRIMARY KEY, actor uuid NOT NULL REFERENCES accounts ON DELETE CASCADE, created timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS entries(actor uuid NOT NULL REFERENCES accounts ON DELETE CASCADE, kind text NOT NULL, key text NOT NULL, value jsonb NOT NULL,
    PRIMARY KEY(actor,kind,key));
CREATE UNIQUE INDEX IF NOT EXISTS agenda_identity ON entries(actor,(value->>'identity')) WHERE kind='events';
CREATE TABLE IF NOT EXISTS activity(id bigserial PRIMARY KEY, actor uuid NOT NULL REFERENCES accounts ON DELETE CASCADE, created timestamptz DEFAULT now(), data jsonb NOT NULL);
CREATE INDEX IF NOT EXISTS activity_actor ON activity(actor,id DESC);
CREATE TABLE IF NOT EXISTS notifications(id bigserial PRIMARY KEY, actor uuid NOT NULL REFERENCES accounts ON DELETE CASCADE,
    source_key text NOT NULL, created timestamptz NOT NULL DEFAULT now(), read_at timestamptz, data jsonb NOT NULL,
    UNIQUE(actor,source_key));
CREATE INDEX IF NOT EXISTS notifications_actor ON notifications(actor,id DESC);
CREATE INDEX IF NOT EXISTS notifications_unread ON notifications(actor,id DESC) WHERE read_at IS NULL;
CREATE TABLE IF NOT EXISTS assistant_jobs(id uuid PRIMARY KEY,actor uuid NOT NULL REFERENCES accounts ON DELETE CASCADE,sid uuid NOT NULL,
    payload jsonb NOT NULL,status text NOT NULL DEFAULT 'queued',result jsonb,created timestamptz DEFAULT now(),started timestamptz);
CREATE INDEX IF NOT EXISTS personal_job_expiry ON assistant_jobs(started) WHERE payload ? 'action';
UPDATE assistant_jobs SET payload=payload-'binary'-'content'-'text'-'inbox'
    WHERE status IN ('done','failed') AND (payload ?| ARRAY['binary','content','text','inbox']);
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS project_id uuid;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS title text;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS model_id text;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS listed boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS conversation_owner ON conversations(actor);
CREATE INDEX IF NOT EXISTS job_transcript ON assistant_jobs(actor,sid,created,id) WHERE payload ? 'prompt';
CREATE INDEX IF NOT EXISTS activity_transcript ON activity(actor,(data->>'sessionId'),id);
CREATE INDEX IF NOT EXISTS job_queue ON assistant_jobs(created) WHERE status='queued';
CREATE INDEX IF NOT EXISTS routine_runs ON assistant_jobs(actor,created DESC) WHERE payload ? 'routineRun';
CREATE TABLE IF NOT EXISTS routines(id uuid PRIMARY KEY, actor uuid NOT NULL REFERENCES accounts ON DELETE CASCADE, prompt text NOT NULL, zone text NOT NULL,
    due timestamptz NOT NULL, repeat_days integer NOT NULL, lease uuid, lease_until timestamptz, sync_mail boolean NOT NULL DEFAULT false);
CREATE TABLE IF NOT EXISTS channel_links(actor uuid NOT NULL REFERENCES accounts ON DELETE CASCADE,channel text NOT NULL,app text NOT NULL,
    sender text NOT NULL,sid uuid NOT NULL REFERENCES conversations ON DELETE CASCADE,PRIMARY KEY(actor,channel),UNIQUE(channel,app,sender));
CREATE TABLE IF NOT EXISTS channel_codes(actor uuid NOT NULL REFERENCES accounts ON DELETE CASCADE,channel text NOT NULL,app text NOT NULL,
    digest text UNIQUE NOT NULL,expires timestamptz NOT NULL,PRIMARY KEY(actor,channel));
CREATE TABLE IF NOT EXISTS channel_events(digest text PRIMARY KEY,actor uuid NOT NULL REFERENCES accounts ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS channel_deliveries(job uuid PRIMARY KEY REFERENCES assistant_jobs ON DELETE CASCADE,status text NOT NULL DEFAULT 'pending',
    started timestamptz);
ALTER TABLE routines ADD COLUMN IF NOT EXISTS sync_mail boolean NOT NULL DEFAULT false;
ALTER TABLE routines ADD COLUMN IF NOT EXISTS on_mail boolean NOT NULL DEFAULT false;
ALTER TABLE routines ADD COLUMN IF NOT EXISTS mail_marker text;
ALTER TABLE routines ADD COLUMN IF NOT EXISTS notify_mail boolean NOT NULL DEFAULT false;
"""


def connect(master=None):
    return psycopg.connect(host=os.environ["DB_HOST"], dbname="assistant",
        user=master["username"] if master else "personal_api",
        password=master["password"] if master else os.environ["DB_APP_PASSWORD"],
        sslmode="verify-full",sslrootcert="/app/rds-ca.pem",connect_timeout=7,row_factory=dict_row)


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    return salt + ":" + hashlib.scrypt(password.encode(),salt=bytes.fromhex(salt),n=2**15,r=8,p=1,maxmem=64*1024*1024).hex()


def account_name(name, password):
    name = name.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.@+-]{2,95}",name) or not 12 <= len(password) <= 256:
        raise ValueError("账号需 3 至 96 个英文字符，密码需 12 至 256 个字符。")
    return name


def add_account(db, name, password, admin=False):
    name=account_name(name,password)
    db.execute("INSERT INTO accounts(id,username,password,admin) VALUES (%s,%s,%s,%s)",(uuid.uuid4(),name,password_hash(password),admin))


def migrate():
    master=json.loads(os.environ["DB_BOOTSTRAP"])
    with connect(master) as db:
        if not db.execute("SELECT 1 FROM pg_roles WHERE rolname='personal_api'").fetchone():
            db.execute("CREATE ROLE personal_api LOGIN")
        db.execute(sql.SQL("ALTER ROLE personal_api PASSWORD {}").format(sql.Literal(os.environ["DB_APP_PASSWORD"])))
        db.execute("GRANT USAGE ON SCHEMA public TO personal_api")
        db.execute(SCHEMA)
        db.execute("GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO personal_api")
        db.execute("GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO personal_api")
        if not db.execute("SELECT 1 FROM accounts WHERE admin").fetchone():
            owner=json.loads(os.environ["OWNER_LOGIN"])
            add_account(db,owner["username"],owner["password"],True)


def session_hash(headers):
    cookie=SimpleCookie()
    cookie.load(headers.get("Cookie",""))
    entry=cookie.get(COOKIE)
    return hashlib.sha256(entry.value.encode()).hexdigest() if entry else ""


def actor(db,headers):
    row=db.execute("SELECT a.id::text,a.username,a.admin FROM accounts a JOIN logins l ON a.id=l.actor WHERE token=%s AND expires>now()",
                   (session_hash(headers),)).fetchone()
    return row


def verify_password(db,name,password,*,unmigrated_only=False):
    attempt=db.execute("""INSERT INTO attempts VALUES(%s,1,now()) ON CONFLICT(name) DO UPDATE SET
      count=CASE WHEN attempts.since<now()-interval '10 minutes' THEN 1 ELSE attempts.count+1 END,
      since=CASE WHEN attempts.since<now()-interval '10 minutes' THEN now() ELSE attempts.since END RETURNING count""",(name,)).fetchone()
    if attempt["count"]>12:
        return None
    row=db.execute("SELECT id,password,cognito_sub FROM accounts WHERE username=%s",(name,)).fetchone()
    stored=row["password"] if row and row["password"] else "00"*16+":"+"00"*64
    valid=hmac.compare_digest(stored,password_hash(password,stored.split(":")[0]))
    if not row or not valid or unmigrated_only and row["cognito_sub"]:
        return None
    db.execute("DELETE FROM attempts WHERE name=%s",(name,))
    return row["id"]


def new_session(db, actor):
    token=secrets.token_urlsafe(32)
    db.execute("DELETE FROM logins WHERE expires<=now()")
    db.execute("INSERT INTO logins VALUES (%s,%s,now()+interval '7 days')",
               (hashlib.sha256(token.encode()).hexdigest(),actor))
    return token


def login(name,password):
    if not isinstance(name,str) or not isinstance(password,str) or not 1<=len(name.strip())<=96 or not 1<=len(password)<=256:
        return None
    name=name.strip().lower()
    if os.getenv("COGNITO_POOL_ID"):
        from backend import identity
        return identity.login(name,password)
    with connect() as db:
        actor=verify_password(db,name,password,unmigrated_only=True)
        return new_session(db,actor) if actor else None


def conversation(db, actor_id, previous):
    if previous:
        sid=str(uuid.UUID(previous))
        if not db.execute("SELECT 1 FROM conversations WHERE id=%s AND actor=%s FOR KEY SHARE",(sid,actor_id)).fetchone():
            raise ValueError("会话不存在。")
        return sid
    sid=str(uuid.uuid4())
    db.execute("INSERT INTO conversations(id,actor) VALUES(%s,%s)",(sid,actor_id))
    return sid


def entries(db,actor_id,kind):
    return [r["value"] for r in db.execute("SELECT value FROM entries WHERE actor=%s AND kind=%s ORDER BY key",(actor_id,kind))]


def audit(db,actor_id,data):
    db.execute("INSERT INTO activity(actor,data) VALUES(%s,%s)",(actor_id,Jsonb(data)))


if __name__ == "__main__":
    migrate()
