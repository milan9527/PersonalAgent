import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import psycopg
from psycopg.rows import dict_row

from backend import routines, users


class Schedules(unittest.TestCase):
    def test_arm_cron_in_users_time_zone_and_round_single_run_forward(self):
        now=datetime(2026,12,21,0,30,tzinfo=timezone.utc)
        monday=datetime(2026,12,21,1,0,tzinfo=timezone.utc)
        row={"due":monday,"repeat_days":7,"zone":"Asia/Shanghai","on_mail":False}
        cron=routines.schedule_options(row,now)
        self.assertEqual(cron["ScheduleExpression"],"cron(0 9 ? * MON *)")
        self.assertEqual(cron["ScheduleExpressionTimezone"],"Asia/Shanghai")
        self.assertLess(cron["StartDate"],monday)
        once=routines.schedule_options({**row,"due":now-timedelta(minutes=1),"repeat_days":0},now)
        self.assertEqual(once["ScheduleExpression"],"at(2026-12-21T00:31:00)")
        self.assertEqual(once["ActionAfterCompletion"],"DELETE")
        check=routines.schedule_options({**row,"on_mail":True},now)
        self.assertEqual(check["ScheduleExpression"],"rate(5 minutes)")
        self.assertEqual(check["StartDate"],monday)

    def test_next_run_maintains_wall_clock_across_dst_and_skips_old_intervals(self):
        friday=datetime(2026,3,6,14,tzinfo=timezone.utc)
        now=datetime(2026,3,8,14,tzinfo=timezone.utc)
        row={"due":friday,"repeat_days":1,"zone":"America/New_York","on_mail":False}
        self.assertEqual(routines.next_due(row,friday,now),datetime(2026,3,9,13,tzinfo=timezone.utc))


@unittest.skipUnless(os.getenv("CHAT_TEST_DATABASE"),"Requires a disposable PostgreSQL database")
class RoutineExecution(unittest.TestCase):
    def setUp(self):
        self.db=psycopg.connect(os.environ["CHAT_TEST_DATABASE"],row_factory=dict_row)
        self.addCleanup(self.db.close)
        schema="t_"+uuid.uuid4().hex
        self.db.execute("CREATE SCHEMA "+schema)
        self.db.execute("SET LOCAL search_path TO "+schema)
        self.db.execute(users.SCHEMA)
        self.actor=uuid.uuid4()
        self.db.execute("INSERT INTO accounts(id,username,password) VALUES(%s,'fixture','unusable')",(self.actor,))
        self.key=uuid.uuid4()
        self.due=datetime(2026,12,21,1,tzinfo=timezone.utc)
        self.invoke=Mock(return_value={"reply":"执行完成"})

    def add(self, days=0, on_mail=False):
        self.db.execute("""INSERT INTO routines(id,actor,prompt,zone,due,repeat_days,on_mail)
                        VALUES(%s,%s,'列出今天任务','Asia/Shanghai',%s,%s,%s)""",
                        (self.key,self.actor,self.due,days,on_mail))

    def run_event(self, time):
        return routines.run(self.db,self.key,time,self.invoke,now=time+timedelta(seconds=20))

    @patch("backend.routines.discard")
    def test_single_execution_commits_result_and_ignores_duplicate(self, discard):
        self.add()
        self.assertEqual(self.run_event(self.due),{"status":"done"})
        self.assertEqual(self.run_event(self.due),{"status":"removed"})
        self.invoke.assert_called_once()
        payload,sid,progress=self.invoke.call_args.args
        self.assertEqual(payload["actor"],str(self.actor))
        self.assertTrue(payload["background"])
        self.assertTrue(callable(progress))
        records=self.db.execute("SELECT data FROM activity").fetchall()
        self.assertEqual([x["data"]["sessionId"] for x in records],[sid])
        self.assertEqual(self.db.execute("SELECT count(*) AS count FROM notifications WHERE read_at IS NULL").fetchone()["count"],1)
        self.assertIsNone(self.db.execute("SELECT * FROM routines").fetchone())
        discard.assert_called_once_with(self.key)

    def test_daily_duplicate_cannot_advance_or_run_a_second_time(self):
        self.add(days=1)
        self.assertEqual(self.run_event(self.due),{"status":"done"})
        self.assertEqual(self.run_event(self.due),{"status":"stale"})
        self.invoke.assert_called_once()
        self.assertEqual(self.db.execute("SELECT due FROM routines").fetchone()["due"],self.due+timedelta(days=1))

    @patch("backend.routines.mail.inbox")
    def test_mail_cadence_only_sends_messages_since_last_marker(self, inbox):
        self.add(on_mail=True)
        inbox.return_value=[{"marker":"original"}]
        self.assertEqual(self.run_event(self.due),{"status":"no_new_mail"})
        self.invoke.assert_not_called()
        inbox.return_value=[{"marker":"new"},{"marker":"original"}]
        self.assertEqual(self.run_event(self.due+timedelta(minutes=5)),{"status":"done"})
        self.assertEqual(self.invoke.call_args.args[0]["inbox"],[{"marker":"new"}])
        row=self.db.execute("SELECT due,mail_marker FROM routines").fetchone()
        self.assertEqual(row,{"due":self.due+timedelta(minutes=10),"mail_marker":"new"})

    def test_manual_background_reports_progress_and_failure_notification(self):
        key=uuid.uuid4()
        routines.create_run(self.db,key,self.actor,"研究任务","Asia/Shanghai",False,False,None)
        def invoke(payload,sid,progress):
            progress({"stage":"tool","tool":"search_web"})
            progress({"stage":"answering","preview":"未完成文本"})
            job=self.db.execute("SELECT * FROM assistant_jobs WHERE id=%s",(key,)).fetchone()
            self.assertEqual(job["status"],"running")
            self.assertEqual(job["result"]["progress"]["stage"],"answering")
            self.assertNotIn("preview",job["result"]["progress"])
            return {"error":"测试超时"}
        self.assertEqual(routines.run_manual(self.db,key,invoke),{"status":"done"})
        self.assertEqual(routines.run_manual(self.db,key,invoke),{"status":"stale"})
        from backend import notifications
        feed=notifications.handle(self.db,self.actor,{"op":"list"})
        self.assertEqual(feed["unread"],1)
        self.assertEqual(feed["items"][0]["data"]["runId"],str(key))
        self.assertEqual(feed["items"][0]["data"]["status"],"failed")
        id_=feed["items"][0]["id"]
        notifications.handle(self.db,uuid.uuid4(),{"op":"read","id":id_})
        self.assertEqual(notifications.status(self.db,self.actor)["unread"],1)
        notifications.handle(self.db,self.actor,{"op":"read","id":id_})
        self.assertEqual(notifications.status(self.db,self.actor)["unread"],0)
        self.assertIsNotNone(notifications.handle(self.db,self.actor,{"op":"list"})["items"][0]["read_at"])
