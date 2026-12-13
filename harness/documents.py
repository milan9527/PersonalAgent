"""Personal file originals and searchable text live inside the actor's EFS directory."""
import base64
import binascii
import hashlib
import io
import json
import re
import shutil
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from defusedxml.ElementTree import fromstring

LIMIT = 20 * 1024 * 1024
CHUNK = 512 * 1024
TEXT_LIMIT = 180000
TEXT_FORMATS = {".txt",".md",".csv",".tsv",".json",".jsonl",".log",".yaml",".yml",".xml",".html",".py",".js",".sql",".ics"}
NO_TEXT = "此文件没有可读取的正文，可下载原件。"


def decode(data):
    try:
        return base64.b64decode(data,validate=True)
    except (ValueError,TypeError,binascii.Error) as exc:
        raise ValueError("文件编码无效。") from exc


def title_of(body):
    title=body["title"].strip()
    if not title or len(title)>240:raise ValueError("文件名应为 1 至 240 个字符。")
    return title


def office_lines(raw,ext):
    with zipfile.ZipFile(io.BytesIO(raw)) as book:
        if len(book.infolist())>12000:raise ValueError("文件内部项目过多。")
        total=0
        def xml(name):
            nonlocal total
            size=book.getinfo(name).file_size
            total+=size
            if size>12_000_000 or total>48_000_000:raise ValueError("表格或文档过于复杂，可拆分后上传。")
            return fromstring(book.read(name))
        if ext==".docx":
            for p in xml("word/document.xml").iterfind(".//{*}p"):
                yield "".join(x.text or "" for x in p.iterfind(".//{*}t"))
        elif ext==".pptx":
            slides=sorted((n for n in book.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml",n)),key=lambda n:int(re.search(r"(\d+)\.xml",n)[1]))
            for n in slides:
                yield "幻灯片 "+re.search(r"(\d+)\.xml",n)[1]
                for p in xml(n).iterfind(".//{*}p"):
                    yield "".join(t.text or "" for t in p.iterfind(".//{*}t"))
        else:
            strings=[]
            if "xl/sharedStrings.xml" in book.namelist():
                strings=["".join(t.text or "" for t in si.iterfind(".//{*}t")) for si in xml("xl/sharedStrings.xml").findall("{*}si")]
            targets={x.get("Id"):x.get("Target","") for x in xml("xl/_rels/workbook.xml.rels")}
            for sheet in xml("xl/workbook.xml").iterfind(".//{*}sheet"):
                target=targets.get(sheet.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"),"")
                path=target.lstrip("/") if target.startswith("/") else "xl/"+target
                if not path.startswith("xl/worksheets/") or path not in book.namelist():continue
                yield "工作表 "+sheet.get("name","")
                for row in xml(path).iterfind(".//{*}sheetData/{*}row"):
                    values=[]
                    for cell in row.findall("{*}c"):
                        val=cell.findtext("{*}v","")
                        if cell.get("t")=="s":val=strings[int(val)]
                        elif cell.get("t")=="inlineStr":val="".join(t.text or "" for t in cell.iterfind(".//{*}t"))
                        elif not val:val=cell.findtext("{*}f","")
                        if val:values.append(cell.get("r","")+"="+val)
                    if values:yield "\t".join(values)


def extract_text(title,raw):
    ext=Path(title).suffix.lower()
    try:
        if ext in TEXT_FORMATS:
            for codec in ("utf-8-sig","utf-16" if raw.startswith((b"\xff\xfe",b"\xfe\xff")) else "gb18030"):
                try:text=raw.decode(codec);break
                except UnicodeError:continue
            else:return "", "无法识别文本编码，可另存为 UTF-8 后上传。"
            return text[:TEXT_LIMIT], "已提取前 18 万字。" if len(text)>TEXT_LIMIT else ""
        if raw.startswith(b"%PDF-"):
            from pypdf import PdfReader
            pdf=PdfReader(io.BytesIO(raw))
            if pdf.is_encrypted:return "", "此 PDF 已加密，解密后可提取正文。"
            lines=((p.extract_text() or "") for p in pdf.pages[:80])
            note="仅提取前 80 页。" if len(pdf.pages)>80 else ""
        elif ext in {".docx",".xlsx",".pptx"}:
            lines=office_lines(raw,ext)
            note=""
        else:return "",NO_TEXT
        text=[]
        length=0
        for line in lines:
            if not line:continue
            length+=len(line)+1
            text.append(line)
            if length>TEXT_LIMIT:
                note="已提取前 18 万字。"
                break
        content="\n".join(text)[:TEXT_LIMIT]
        return content,note if content.strip() else "未提取到文字。扫描件和图片需要 OCR，可下载原件。"
    except Exception:
        return "", "未能提取正文，可下载原件，或另存为标准 Office、文本或 PDF 后重试。"


def metadata_path(directory,key):
    return directory/(str(uuid.UUID(key))+".json")


def write_json(path,value):
    tmp=path.with_name(uuid.uuid4().hex+".tmp")
    try:
        tmp.write_text(json.dumps(value,ensure_ascii=False),encoding="utf8")
        tmp.replace(path)
    finally:tmp.unlink(missing_ok=True)


def save_bytes(directory,key,title,raw):
    path=metadata_path(directory,key)
    content,note=extract_text(title,raw)
    data={"title":title,"content":content,"note":note,"size":len(raw),"original":True}
    tmp=directory/(uuid.uuid4().hex+".tmp")
    try:
        tmp.write_bytes(raw)
        tmp.replace(path.with_suffix(".bin"))
        write_json(path,data)
    finally:tmp.unlink(missing_ok=True)
    return {"id":key,"title":title,"size":len(raw),"note":note}


def upload(directory,body):
    title=title_of(body)
    key=str(uuid.uuid4())
    if "binary" in body:
        raw=decode(body["binary"])
        if not 0<len(raw)<=700000:raise ValueError("文件过大，请使用分片上传。")
        return save_bytes(directory,key,title,raw)
    content=body.get("content","")
    if not isinstance(content,str) or not 0<len(content.encode())<=700000:raise ValueError("文件过大或为空。")
    write_json(metadata_path(directory,key),{"title":title,"content":content})
    return {"id":key,"title":title}


def multipart(directory,action,body):
    staging=directory/".uploads"
    if action=="files.begin":
        title=title_of(body)
        size=body["size"]
        digest=body["sha256"]
        if type(size)!=int or not 0<size<=LIMIT or not re.fullmatch(r"[a-f0-9]{64}",digest):raise ValueError("文件应在 20 MiB 以内。")
        staging.mkdir(mode=0o700,exist_ok=True)
        for old in staging.iterdir():
            if old.is_dir() and time.time()-old.stat().st_mtime>86400:shutil.rmtree(old)
        key=str(uuid.uuid4())
        folder=staging/key
        folder.mkdir(mode=0o700)
        write_json(folder/"manifest",{"title":title,"size":size,"sha256":digest})
        return {"id":key,"chunkSize":CHUNK}
    key=str(uuid.UUID(body["id"]))
    folder=staging/key
    if action=="files.finish" and metadata_path(directory,key).exists():
        return {"id":key,"title":json.loads(metadata_path(directory,key).read_text())["title"]}
    spec=json.loads((folder/"manifest").read_text())
    count=(spec["size"]+CHUNK-1)//CHUNK
    if action=="files.part":
        index=body["index"]
        if type(index)!=int or not 0<=index<count:raise ValueError("文件分片编号无效。")
        raw=decode(body["binary"])
        if len(raw)!=min(CHUNK,spec["size"]-index*CHUNK):raise ValueError("文件分片长度不符。")
        path=folder/str(index)
        temp=folder/(uuid.uuid4().hex+".tmp")
        temp.write_bytes(raw);temp.replace(path)
        return {"received":index}
    raw=b"".join((folder/str(i)).read_bytes() for i in range(count))
    if hashlib.sha256(raw).hexdigest()!=spec["sha256"]:raise ValueError("文件校验失败，请重新上传。")
    result=save_bytes(directory,key,spec["title"],raw)
    shutil.rmtree(folder)
    return result


def read(directory,key,include_binary=False):
    path=metadata_path(directory,key)
    doc=json.loads(path.read_text())
    # Previous releases kept originals in the JSON envelope and extracted only PDFs.
    if doc.get("binary") and not doc.get("content") and not doc.get("note"):
        doc["content"],doc["note"]=extract_text(doc["title"],decode(doc["binary"]))
    if doc.get("original") and include_binary and doc["size"]<=700000:
        doc["binary"]=base64.b64encode(path.with_suffix(".bin").read_bytes()).decode()
    if not include_binary:doc.pop("binary",None)
    return {"id":key,**doc}


def chunk(directory,body):
    path=metadata_path(directory,body["id"])
    index=body["index"]
    if type(index)!=int or index<0 or not path.is_file():raise ValueError("文件或分片不存在。")
    with path.with_suffix(".bin").open("rb") as f:
        if index*CHUNK>=f.seek(0,2):raise ValueError("文件分片不存在。")
        f.seek(index*CHUNK)
        return {"binary":base64.b64encode(f.read(CHUNK)).decode()}


def listing(directory):
    rows=[]
    for path in directory.glob("*.json"):
        try:
            doc=json.loads(path.read_text())
            size=doc.get("size")
            if size is None:size=len(decode(doc["binary"])) if doc.get("binary") else len(doc.get("content","").encode())
            updated=datetime.fromtimestamp(path.stat().st_mtime,timezone.utc).isoformat()
            rows.append({"id":path.stem,"title":doc["title"],"size":size,"updated":updated})
        except FileNotFoundError:continue
    return sorted(rows,key=lambda r:r["updated"],reverse=True)


def search(directory,query):
    query=query.strip().casefold()
    if not 1<=len(query)<=240:raise ValueError("请输入 1 至 240 字的关键词。")
    matches=[]
    for row in listing(directory):
        try:content=read(directory,row["id"]).get("content","")
        except FileNotFoundError:continue
        index=content.casefold().find(query)
        if index<0 and query not in row["title"].casefold():continue
        row["snippet"]=content[max(0,index-45):max(0,index)+len(query)+85]
        matches.append(row)
        if len(matches)==40:break
    return matches


def create_office(directory,title,kind,data):
    title=title_of({"title":title})
    if kind not in ("docx","xlsx","pptx"):raise ValueError("请选择 Word、Excel 或 PowerPoint 格式。")
    if not title.lower().endswith("."+kind):title+="."+kind
    if len(title)>240 or not isinstance(data,str) or len(data)>120000:raise ValueError("文件名或内容过长。")
    items=json.loads(data)
    if not isinstance(items,list) or not items:raise ValueError("文档内容不能为空。")
    stream=io.BytesIO()
    if kind=="xlsx":
        from openpyxl import Workbook
        if len(items)>3000:raise ValueError("每份工作簿最多 3000 行。")
        workbook=Workbook()
        sheet=workbook.active
        sheet.title="数据"
        for index,row in enumerate(items,1):
            if not isinstance(row,list) or not 1<=len(row)<=80:raise ValueError("需要二维数据表，每行最多 80 列。")
            for column,value in enumerate(row,1):
                if value is not None and type(value) not in (str,int,float,bool):raise ValueError("表格单元格需要文本、数值或布尔值。")
                cell=sheet.cell(index,column,value)
                if isinstance(value,str):cell.data_type="s"
        sheet.freeze_panes="A2"
        workbook.save(stream)
    else:
        if len(items)>(60 if kind=="pptx" else 1000):raise ValueError("章节或幻灯片过多。")
        if kind=="docx":
            from docx import Document
            document=Document()
            document.add_heading(Path(title).stem,0)
        else:
            from pptx import Presentation
            document=Presentation()
        for item in items:
            if not isinstance(item,dict) or not isinstance(item.get("heading",""),str) or not isinstance(item.get("text"),str):
                raise ValueError("每项需要 heading 标题和 text 正文。")
            heading,body=item.get("heading",""),item["text"]
            if kind=="docx":
                if heading:document.add_heading(heading,1)
                for line in body.splitlines():document.add_paragraph(line)
            else:
                slide=document.slides.add_slide(document.slide_layouts[1])
                slide.shapes.title.text=heading
                slide.placeholders[1].text=body
        document.save(stream)
    return save_bytes(directory,str(uuid.uuid4()),title,stream.getvalue())
