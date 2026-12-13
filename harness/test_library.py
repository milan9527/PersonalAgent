import base64
import hashlib
import io
import json
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest.mock import patch
from harness import documents, personal


def office(parts):
    buffer=io.BytesIO()
    with zipfile.ZipFile(buffer,"w",zipfile.ZIP_DEFLATED) as archive:
        for path,xml in parts.items():archive.writestr(path,xml)
    return buffer.getvalue()


class LibraryTest(unittest.TestCase):
    def test_old_word_and_modern_office(self):
        fixtures={
            "docx":({"word/document.xml":'<d xmlns="x"><p><r><t>交接编号</t></r><r><t> BIRCH</t></r></p></d>'},"交接编号 BIRCH"),
            "pptx":({"ppt/slides/slide2.xml":'<s xmlns="x"><p><t>核心结论</t></p></s>',"ppt/slides/slide1.xml":'<s xmlns="x"><p><t>背景</t></p></s>'},"幻灯片 1\n背景\n幻灯片 2\n核心结论"),
            "xlsx":({"xl/workbook.xml":'<book xmlns="x" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="收入" r:id="r1"/></sheets></book>',
                     "xl/_rels/workbook.xml.rels":'<rels><rel Id="r1" Target="worksheets/sheet3.xml"/></rels>',
                     "xl/sharedStrings.xml":'<sst xmlns="x"><si><t>合计</t></si></sst>',
                     "xl/worksheets/sheet3.xml":'<s xmlns="x"><sheetData><row><c r="A1" t="s"><v>0</v></c><c r="C1"><v>320</v></c></row></sheetData></s>'},"工作表 收入\nA1=合计\tC1=320")}
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            for ext,(parts,expected) in fixtures.items():
                raw=office(parts);key=str(uuid.uuid4())
                original={"title":"test."+ext,"binary":base64.b64encode(raw).decode(),"content":""}
                (folder/(key+".json")).write_text(json.dumps(original))
                self.assertIn(expected,documents.read(folder,key)["content"])
                self.assertEqual(documents.read(folder,key,True)["binary"],original["binary"])
            self.assertEqual(len(documents.search(folder,"BIRCH")),1)

    def test_complete_retry_and_original_chunks(self):
        raw=b"x"*(documents.CHUNK*2)+b"done"
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            key=documents.multipart(folder,"files.begin",{"title":"large.txt","size":len(raw),"sha256":hashlib.sha256(raw).hexdigest()})["id"]
            for i in (2,0,0,1):
                documents.multipart(folder,"files.part",{"id":key,"index":i,"binary":base64.b64encode(raw[i*documents.CHUNK:(i+1)*documents.CHUNK])})
            for _ in range(2):
                self.assertEqual(documents.multipart(folder,"files.finish",{"id":key})["id"],key)
            self.assertEqual(len(documents.listing(folder)),1)
            self.assertEqual(b"".join(base64.b64decode(documents.chunk(folder,{"id":key,"index":i})["binary"]) for i in range(3)),raw)
            self.assertTrue(documents.read(folder,key)["note"])

    def test_exported_office_files_open_in_native_readers(self):
        from docx import Document
        from openpyxl import load_workbook
        from pptx import Presentation
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            for ext,reader in [("docx",Document),("xlsx",load_workbook),("pptx",Presentation)]:
                items=[["编号","预算"],["BIRCH",320]] if ext=="xlsx" else [{"heading":"编号","text":"BIRCH"}]
                doc=documents.create_office(folder,"导出",ext,json.dumps(items))
                raw=base64.b64decode(documents.read(folder,doc["id"],True)["binary"])
                parsed=reader(io.BytesIO(raw))
                if ext=="xlsx":self.assertEqual(parsed.active["B2"].value,320)
                elif ext=="docx":self.assertIn("BIRCH",[p.text for p in parsed.paragraphs])
                else:self.assertIn("BIRCH",parsed.slides[0].placeholders[1].text)
                self.assertTrue(doc["title"].endswith("."+ext))

    def test_lagging_memory_index(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict("os.environ",{"PERSONAL_ASSISTANT_HOME":tmp}),patch.object(personal.boto3,"client") as factory:
            c=factory.return_value
            c.batch_create_memory_records.return_value={"successfulRecords":[{"memoryRecordId":"record-1"}],"failedRecords":[]}
            c.batch_update_memory_records.return_value=c.batch_create_memory_records.return_value
            c.list_memory_records.return_value={"memoryRecordSummaries":[]}
            c.retrieve_memory_records.return_value={"memoryRecordSummaries":[]}
            a,b=str(uuid.uuid4()),str(uuid.uuid4())
            def mem(action,actor=a,**args):return personal.memory("memory."+action,actor,"test",args)
            key=mem("save",text="记住")["record"]["id"]
            self.assertEqual(mem("list")["records"][0]["text"],"记住")
            self.assertEqual(mem("list",b)["records"],[])
            mem("update",id=key,text="修订")
            self.assertEqual(mem("search",prompt="我的偏好")["records"][0]["text"],"修订")
            mem("delete",id=key)
            c.list_memory_records.return_value={"memoryRecordSummaries":[{"memoryRecordId":key,"content":{"text":"旧版本"}}]}
            self.assertEqual(mem("list")["records"],[])
