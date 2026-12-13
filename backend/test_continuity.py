import json
import os
import tempfile
import unittest
import uuid
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from backend import briefs, goals, microsoft, mail, users
from harness import documents, projects


class ProjectTest(unittest.TestCase):
    def test_snapshots_citations_and_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"a";folder=root/"documents";folder.mkdir(parents=True)
            docs=[documents.upload(folder,{"title":n+".txt","content":n+"\n预算："+str(value)})["id"] for n,value in [("初版",80),("新版",95)]]
            def action(name,**fields):return projects.manage(root,"projects."+name,fields)
            p=action("create",title="核价",fileIds=docs,instructions="引用行号")["project"];key=p["id"]
            text,refs=projects.context(root,key)
            self.assertIn("L2 预算：95",text);self.assertEqual(len(refs),2)
            action("edit",id=key,expected=1,title="第二版",fileIds=docs[1:])
            with self.assertRaises(ValueError):action("edit",id=key,expected=1,title="旧页面",fileIds=[])
            self.assertIn("80",action("source",id=key,version=1,fileId=docs[0])["content"])
            restored=action("restore",id=key,expected=2,version=1)["project"];self.assertEqual(restored["version"],3)
            with self.assertRaises(ValueError):projects.manage(Path(tmp)/"b","projects.get",{"id":key})


@unittest.skipUnless(os.getenv("CHAT_TEST_DATABASE"),"Requires a disposable PostgreSQL database")
class DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.db=psycopg.connect(os.environ["CHAT_TEST_DATABASE"],row_factory=dict_row);self.addCleanup(self.db.close)
        schema="t_"+uuid.uuid4().hex;self.db.execute("CREATE SCHEMA "+schema);self.db.execute("SET LOCAL search_path TO "+schema)
        self.db.execute(users.SCHEMA);self.actor=str(uuid.uuid4())
        self.db.execute("INSERT INTO accounts(id,username,password) VALUES(%s,'sample','unused')",(self.actor,))

    def test_microsoft_authorization_and_graph(self):
        db,a=self.db,self.actor;client=str(uuid.uuid4());microsoft.configure(db,client)
        challenge={"device_code":"fixture","verification_uri":"https://microsoft.com/devicelogin","user_code":"XYZ","expires_in":600}
        with patch.object(microsoft,"token_request",return_value=challenge):
            public=microsoft.authorize(db,a,"ms-start")
            self.assertEqual(public["userCode"],"XYZ");self.assertNotIn("device_code",public)
        self.assertTrue(microsoft.authorize(db,a,"ms-poll")["pending"])
        db.execute("UPDATE microsoft_mail_pending SET next_poll=now()")
        with patch.object(microsoft,"token_request",return_value={"access_token":"test","refresh_token":"test-refresh"}),patch.object(microsoft,"graph",return_value={"mail":"sample@hotmail.com"}),patch.object(mail,"store_secret") as save:
            public=microsoft.authorize(db,a,"ms-poll");self.assertEqual(public["provider"],"microsoft");self.assertEqual(save.call_args.args[1]["refresh_token"],"test-refresh")
        with patch.object(microsoft,"access_token",return_value="fixture"),patch.object(microsoft,"graph",return_value={"value":[{"id":"1","from":{},"receivedDateTime":"today","subject":"Meeting","bodyPreview":"Agenda"}]}) as graph:
            self.assertEqual(microsoft.inbox(a)[0]["body"],"Agenda")
            microsoft.send(a,{"subject":"x","body":"y","to":"fixture@example.invalid"})
            self.assertEqual(graph.call_args.args[1],"/me/sendMail")

    def test_brief_and_resume(self):
        db,a=self.db,self.actor
        goal=goals.change(db,a,{"op":"add","title":"准备展览","steps":["确认清单","核对预算"]})["goal"]
        first=goals.change(db,a,{"op":"advance","id":goal["id"]})["job"]
        self.assertEqual(goals.change(db,a,{"op":"advance","id":goal["id"]})["job"],first)
        db.execute("UPDATE assistant_jobs SET status='failed' WHERE id=%s",(first,))
        retry=goals.change(db,a,{"op":"advance","id":goal["id"]})["job"];self.assertNotEqual(retry,first)
        goals.checkpoint(db,a,{"goalId":goal["id"],"goalStep":0},retry,{"reply":"成果一"})
        goals.change(db,a,{"op":"step","id":goal["id"],"index":0,"done":True})
        nextjob=goals.change(db,a,{"op":"advance","id":goal["id"]})["job"];self.assertNotEqual(nextjob,retry)
        date=datetime.now(timezone.utc).date().isoformat()
        for kind,key,value in [("events","e",{"title":"雪桥","date":date,"time":"12:00"}),("mail","inbox",[{"subject":"雪桥会议","from":"one@example.invalid"}])]:
            db.execute("INSERT INTO entries VALUES(%s,%s,%s,%s)",(a,kind,key,Jsonb(value)))
        prefs={**briefs.DEFAULT,"enabled":True,"at":"06:00"}
        self.assertEqual(briefs.delivery(prefs,datetime(2026,1,1,5,tzinfo=timezone.utc)).hour,7)
        briefs.handle(db,a,{"op":"settings",**prefs});db.execute("UPDATE brief_settings SET due=now()-interval '1 minute',prefs=prefs||%s",(Jsonb({"quietFrom":"00:00","quietTo":"00:00"}),))
        briefs.tick(db)
        r=briefs.handle(db,a,{"op":"list"})["reports"][0]
        self.assertEqual((r["agenda"][0]["mail"],r["goals"][0]["next"]),(["雪桥会议"],"核对预算"))
