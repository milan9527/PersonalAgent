import base64
import hashlib
import json
import os
import struct
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode
from xml.etree.ElementTree import Element, SubElement, tostring

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from backend import channels


def xml(fields):
    root=Element("xml")
    for key,value in fields.items():SubElement(root,key).text=value
    return tostring(root,encoding="utf-8")


class CallbackFixture:
    def __init__(self,channel):
        self.channel=channel
        self.key=os.urandom(32)
        self.cfg={"appId":"wxfixture","corpId":"corp" if channel=="wecom" else "",
                  "agentId":"10","appSecret":"test","encryptKey":"encrypt","verificationToken":"verify",
                  "aesKey":base64.b64encode(self.key).decode()[:-1],"token":"fixture"}
        self.timestamp=str(int(time.time()))

    def encrypt(self,plain,key,iv,n):
        pad=n-len(plain)%n
        enc=Cipher(algorithms.AES(key),modes.CBC(iv)).encryptor()
        return enc.update(plain+bytes([pad])*pad)+enc.finalize()

    def wx_packet(self,plain):
        receiver=(self.cfg["corpId"] or self.cfg["appId"]).encode()
        msg=os.urandom(16)+struct.pack(">I",len(plain))+plain+receiver
        enc=base64.b64encode(self.encrypt(msg,self.key,self.key[:16],32)).decode()
        return enc,hashlib.sha1("".join(sorted([enc,self.timestamp,"abc","fixture"])).encode()).hexdigest()

    def feishu_packet(self,body):
        iv=os.urandom(16);key=hashlib.sha256(self.cfg["encryptKey"].encode()).digest()
        enc=iv+self.encrypt(json.dumps(body).encode(),key,iv,16)
        raw=json.dumps({"encrypt":base64.b64encode(enc).decode()}).encode()
        signature=hashlib.sha256((self.timestamp+"abc"+self.cfg["encryptKey"]).encode()+raw).hexdigest()
        return "/api/feishu/webhook",{"X-Lark-Request-Timestamp":self.timestamp,"X-Lark-Request-Nonce":"abc","X-Lark-Signature":signature},raw

    def packet(self,text,mid="msg-1",sender="sender1",chat="p2p"):
        if self.channel=="feishu":
            return self.feishu_packet({"schema":"2.0","header":{"token":"verify","app_id":"wxfixture","event_type":"im.message.receive_v1"},
                "event":{"message":{"message_id":mid,"chat_type":chat,"message_type":"text","content":json.dumps({"text":text})},
                         "sender":{"sender_type":"user","sender_id":{"open_id":sender}}}})
        enc,sig=self.wx_packet(xml({"AgentID":"10","FromUserName":sender,"MsgId":mid,"MsgType":"text","Content":text}))
        path="/api/"+self.channel+"/webhook?"+urlencode({"timestamp":self.timestamp,"nonce":"abc","msg_signature":sig})
        return path,{},xml({"Encrypt":enc})


class Callbacks(unittest.TestCase):
    def test_private_text_and_forged_signature(self):
        for channel in channels.NAMES:
            with self.subTest(channel=channel):
                f=CallbackFixture(channel)
                path,headers,raw=f.packet("整理明日日程")
                self.assertEqual(channels.callback(channel,f.cfg,"POST",path,headers,raw)[1],("sender1","msg-1","整理明日日程"))
                with self.assertRaises(channels.InvalidCallback):
                    channels.callback(channel,f.cfg,"POST",path.replace("nonce=abc","nonce=bad"),{**headers,"X-Lark-Signature":"invalid"},raw)

    def test_platform_verification(self):
        f=CallbackFixture("wechat")
        sig=hashlib.sha1("".join(sorted([f.timestamp,"abc","fixture"])).encode()).hexdigest()
        p="?"+urlencode({"timestamp":f.timestamp,"nonce":"abc","signature":sig,"echostr":"passed"})
        self.assertEqual(channels.callback("wechat",f.cfg,"GET",p,{},b""),("passed",None))
        f=CallbackFixture("wecom");enc,sig=f.wx_packet(b"passed")
        p="?"+urlencode({"timestamp":f.timestamp,"nonce":"abc","msg_signature":sig,"echostr":enc})
        self.assertEqual(channels.callback("wecom",f.cfg,"GET",p,{},b""),("passed",None))
        f=CallbackFixture("feishu");p,h,r=f.feishu_packet({"type":"url_verification","challenge":"passed","token":"verify"})
        self.assertEqual(channels.callback("feishu",f.cfg,"POST",p,{},r),({"challenge":"passed"},None))
        p,h,r=f.packet("私密",chat="group");self.assertIsNone(channels.callback("feishu",f.cfg,"POST",p,h,r)[1])
        with self.assertRaises(channels.InvalidCallback):
            channels.callback("feishu",{**f.cfg,"verificationToken":"wrong"},"POST",p,h,r)

    def test_reply_transports(self):
        for channel in channels.NAMES:
            f=CallbackFixture(channel)
            response={"code":0} if channel=="feishu" else {"errcode":0}
            with patch.object(channels,"access_token",return_value="token"),patch.object(channels,"request_json",return_value=response) as send:
                channels.reply(channel,f.cfg,"sender1","job1",{"reply":"你好"})
                url,body,*_=send.call_args.args
                self.assertEqual(body.get("receive_id") or body.get("touser"),"sender1")
                self.assertTrue(url.startswith("https://"))
                if channel=="feishu":self.assertEqual(json.loads(body["content"]),{"text":"你好"})
                else:self.assertEqual(body["text"],{"content":"你好"})
