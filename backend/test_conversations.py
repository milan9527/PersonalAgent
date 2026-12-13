import os
import unittest
import uuid
from unittest.mock import patch

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from backend import conversations, users, channels


@unittest.skipUnless(os.getenv("CHAT_TEST_DATABASE"), "set CHAT_TEST_DATABASE for PostgreSQL integration tests")
class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["CHAT_TEST_DATABASE"],row_factory=dict_row)
        self.addCleanup(self.db.close)
        schema="t_"+uuid.uuid4().hex
        self.db.execute("CREATE SCHEMA "+schema)
        self.db.execute("SET LOCAL search_path TO "+schema)
        # All fixture data and DDL are rolled back by closing this transaction.
        self.db.execute(users.SCHEMA)
        self.actors=[str(uuid.uuid4()) for _ in range(2)]
        for actor in self.actors:
            self.db.execute("INSERT INTO accounts VALUES (%s,%s,'test',false)",(actor,actor))
        self.actor=self.actors[0]

    def call(self,op,**args):
        return conversations.handle(self.db,self.actor,{"op":op,**args})

    def test_transcript(self):
        old=users.conversation(self.db,self.actor,None)
        blank=self.call("create")["id"]
        users.conversation(self.db,self.actor,None)
        for i in range(58):
            users.audit(self.db,self.actor,{"sessionId":old,"prompt":str(i),"reply":str(i)})
        job=str(uuid.uuid4())
        self.db.execute("""INSERT INTO assistant_jobs(id,actor,sid,payload,status,result) VALUES(%s,%s,%s,%s,'done',%s)""",
                        (job,self.actor,old,Jsonb({"prompt":"from app","channel":"feishu"}),Jsonb({"reply":"ok"})))
        users.audit(self.db,self.actor,{"sessionId":old,"prompt":"from app","reply":"ok"})
        self.assertEqual({r["id"] for r in self.call("list")["items"]},{old,blank})
        self.call("rename",id=old,title="长期研究")
        self.assertEqual([r["id"] for r in self.call("list",search="研究")["items"]],[old])
        rows=[];mark=None
        while True:
            page=self.call("messages",id=old,before=mark)
            rows.extend(page["items"]);mark=page["next"]
            if not mark:break
        self.assertEqual(len(rows),59)
        self.assertEqual(len({r["id"] for r in rows}),59)
        self.actor=self.actors[1]
        self.assertEqual(self.call("list")["items"],[])
        for op in ("rename","messages"):
            with self.assertRaises(ValueError):self.call(op,id=old,title="other")

    def test_more_than_one_page_of_threads(self):
        expected={self.call("create")["id"] for _ in range(37)}
        first=self.call("list")
        self.assertEqual(len(first["items"]),30)
        second=self.call("list",before=first["next"])
        self.assertIsNone(second["next"])
        self.assertEqual(expected,{r["id"] for r in first["items"]+second["items"]})

    def test_delivery_requires_link_and_approval(self):
        key=str(uuid.uuid4());draft={"id":key,"channel":"feishu","body":"摘要"}
        channels.save_drafts(self.db,self.actor,{"messages":[draft]})
        def approve(actor):return channels.drafts(self.db,actor,{"op":"approve","id":key})
        self.assertIn("error",approve(self.actors[1]))
        self.assertIn("error",approve(self.actor))
        sid=self.call("create")["id"]
        self.db.execute("INSERT INTO channel_links VALUES(%s,'feishu','app','recipient',%s)",(self.actor,sid))
        with patch.object(channels,"config",return_value={"appId":"app"}):
            self.assertEqual(approve(self.actor)["draft"]["status"],"pending")
            self.assertIn("error",approve(self.actor))
        self.assertEqual(channels.drafts(self.db,self.actor,{})["items"][0]["status"],"pending")
        self.assertEqual(self.call("messages",id=sid)["items"],[])
