import unittest
from contextlib import nullcontext
from unittest.mock import MagicMock, call, patch
from backend import mail


class ProviderTest(unittest.TestCase):
    @patch.dict(mail.os.environ,{"MAIL_SECRET_PREFIX":"fixture"})
    def test_netease_identification(self):
        box=MagicMock()
        # Exercise imaplib's parser on the wire format used by imap.163.com.
        box.capability.return_value=("OK", [b"IMAP4rev1 XLIST ID LITERAL+"])
        box._encoding="ascii"
        mail.imaplib.IMAP4._get_capabilities(box)
        box.xatom.return_value=("OK", [b"ID completed"])
        box.select.return_value=("OK",[b"0"])
        with patch.object(mail.imaplib,"IMAP4_SSL",return_value=nullcontext(box)) as dial, patch.object(mail.boto3,"client"):
            for provider in ("163","126","yeah","qq","exmail","gmail","icloud"):
                with self.subTest(provider=provider):
                    box.reset_mock()
                    mail.connect("fixture",provider,"unit@example.invalid","test")
                    self.assertEqual(dial.call_args.args[0],mail.HOSTS[provider][0])
                    box.login.assert_called_once_with("unit@example.invalid","test")
                    box.select.assert_called_once_with("INBOX",readonly=True)
                    self.assertEqual(box.xatom.called, provider in ("163","126","yeah"))
                    if box.xatom.called:
                        self.assertEqual(box.method_calls[:3], [
                            call.login("unit@example.invalid","test"),
                            call.xatom("ID", box.xatom.call_args.args[1]),
                            call.select("INBOX", readonly=True),
                        ])

    def test_unsafe_login_does_not_save_or_sync(self):
        box=MagicMock()
        box.capabilities=("IMAP4REV1", "ID")
        box.xatom.return_value=("OK", [b"ID completed"])
        box.select.return_value=("NO", [b"EXAMINE Unsafe Login."])
        acct={"provider":"163","address":"unit@163.com","password":"test"}
        with patch.object(mail.imaplib,"IMAP4_SSL",return_value=nullcontext(box)), \
             patch.object(mail,"store_secret") as store, patch.object(mail,"get",return_value=acct):
            with self.assertRaisesRegex(mail.InboxAccessError,"Unsafe Login"):
                mail.connect("fixture", **acct)
            with self.assertRaisesRegex(mail.InboxAccessError,"Unsafe Login"):
                mail.inbox("fixture")
        store.assert_not_called()
        box.uid.assert_not_called()

    def test_each_provider_uses_its_own_smtp(self):
        for provider,(_,host) in mail.HOSTS.items():
            with self.subTest(provider=provider):
                server=MagicMock()
                acct={"provider":provider,"address":"unit@example.invalid","password":"test"}
                with patch.object(mail,"get",return_value=acct), \
                     patch.object(mail.smtplib,"SMTP_SSL",return_value=nullcontext(server)) as ssl, \
                     patch.object(mail.smtplib,"SMTP",return_value=nullcontext(server)) as smtp:
                    mail.send("fixture",{"to":"recipient@example.invalid","id":"fixture","subject":"测试","body":"正文"})
                    if provider=="icloud":
                        self.assertEqual(smtp.call_args.args,(host,587))
                        server.starttls.assert_called_once()
                    else:
                        self.assertEqual(ssl.call_args.args,(host,465))
                    server.login.assert_called_once_with(acct["address"],acct["password"])
                    self.assertEqual(server.send_message.call_args.args[0]["Subject"],"测试")
