import MarkdownIt from 'markdown-it';
import {saveBlob} from './android-client.js';
import Papa from 'papaparse';

const markdown = new MarkdownIt({html:false, linkify:false});
markdown.disable('image');
markdown.validateLink = url => /^https?:\/\//i.test(url);
const linkOpen = markdown.renderer.rules.link_open;
markdown.renderer.rules.link_open = (tokens, idx, options, env, renderer) => {
  tokens[idx].attrSet('target','_blank');
  tokens[idx].attrSet('rel','noopener noreferrer');
  return linkOpen ? linkOpen(tokens,idx,options,env,renderer) : renderer.renderToken(tokens,idx,options);
};

function filterTable(records) {
  const root = document.createElement('section');
  if (!records.length) return root;
  const filter = document.createElement('input');
  filter.type = 'search';
  filter.placeholder = '筛选表格';
  filter.setAttribute('aria-label',filter.placeholder);
  const table = document.createElement('table');
  const heading = table.createTHead().insertRow();
  for (const title of records[0]) {
    const cell = document.createElement('th');
    cell.textContent = title;
    heading.append(cell);
  }
  const body = table.createTBody();
  const status = document.createElement('p');
  function draw() {
    const query = filter.value.trim().toLocaleLowerCase();
    const matches = records.slice(1).filter(row=>row.some(s=>String(s).toLocaleLowerCase().includes(query)));
    const part = document.createDocumentFragment();
    for (const row of matches.slice(0,300)) {
      const tr = document.createElement('tr');
      for (const s of row) tr.insertCell().textContent = s;
      part.append(tr);
    }
    body.replaceChildren(part);
    status.textContent = matches.length > 300 ? '显示前 300 行，共 '+matches.length+' 行。' : '共 '+matches.length+' 行。';
  }
  filter.oninput = draw;
  draw();
  root.append(filter,status,table);
  return root;
}

function artifact(content) {
  const {kind,rows}=JSON.parse(content);
  if(!Array.isArray(rows)||!rows.length) throw new Error('作品缺少数据。');
  if(kind==='table')return filterTable(rows);
  const result=document.createElement('section');
  if(kind==='cards'){
    for(const [question,answer] of rows){
      const card=document.createElement('details'),summary=document.createElement('summary'),text=document.createElement('p');
      summary.textContent=question;text.textContent=answer;card.append(summary,text);result.append(card);
    }
  }else if(kind==='chart'){
    const max=Math.max(1,...rows.map(r=>Math.abs(Number(r[1]))));
    for(const [name,value] of rows){
      const row=document.createElement('div'),label=document.createElement('span'),bar=document.createElement('meter');
      label.textContent=name+' · '+value;bar.min=0;bar.max=max;bar.value=Math.abs(Number(value));bar.setAttribute('aria-label',label.textContent);
      row.className='chart-row';row.append(label,bar);result.append(row);
    }
  }else throw new Error('未知作品格式。');
  return result;
}

export function assistantReply(result) {
  const reply=document.createElement('div');
  reply.className='assistant-reply';
  const body=document.createElement('div');
  body.innerHTML=markdown.render(result.reply || result.error || '');
  reply.append(body);
  const sources=document.createElement('ul');
  for(const source of result.sources || []) {
    let url;
    try { url=new URL(source.url); } catch { continue; }
    if(url.protocol!=='https:' || url.username || url.password)continue;
    const item=document.createElement('li'), link=document.createElement('a');
    link.href=url.href;link.target='_blank';link.rel='noopener noreferrer';
    link.textContent=(source.title || url.hostname)+' · '+url.hostname;
    item.append(link);sources.append(item);
  }
  if(sources.children.length) {
    const label=document.createElement('strong');
    label.textContent='已查阅来源';reply.append(label,sources);
  }
  if(result.model) {
    const label=document.createElement('small');
    label.textContent='模型 · '+result.model;reply.append(label);
  }
  return reply;
}

export function merchantLinks(container, merchants=[]) {
  for(const entry of merchants){
    let target;
    try{target=new URL(entry.url);}catch{continue;}
    if(target.protocol!=='https:')continue;
    const card=document.createElement('section'),name=document.createElement('strong'),summary=document.createElement('p'),link=document.createElement('a');
    card.className='resource-card';name.textContent=entry.title;summary.textContent=entry.details;
    link.textContent='前往 '+target.hostname+' 办理';link.href=target.href;link.target='_blank';link.rel='noopener noreferrer';
    card.append(name,summary,link);container.append(card);
  }
}

const transferSize=512*1024;
const bytesOf=encoded=>Uint8Array.from(atob(encoded),c=>c.charCodeAt(0));
function encodedBlob(blob){
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);
    reader.onerror=()=>reject(reader.error);reader.readAsDataURL(blob);
  });
}

export function openDocument(doc,api){
  const dialog=document.querySelector('#document-view'),body=dialog.querySelector('article');
  dialog.querySelector('h2').textContent=doc.title;
  body.replaceChildren();
  const suffix=doc.title.toLowerCase().split('.').at(-1);
  if(doc.title.endsWith('.artifact.json')){
    try{body.append(artifact(doc.content));}catch{body.textContent=doc.content;}
  }else if(suffix==='csv')body.append(filterTable(Papa.parse(doc.content,{skipEmptyLines:true}).data));
  else if(doc.binary&&['png','jpg','jpeg','webp','gif'].includes(suffix)){
    const img=new Image();img.alt=doc.title;
    const url=URL.createObjectURL(new Blob([bytesOf(doc.binary)],{type:'image/'+(suffix==='jpg'?'jpeg':suffix)}));
    img.src=url;body.append(img);dialog.addEventListener('close',()=>URL.revokeObjectURL(url),{once:true});
  }else if(suffix==='md'||!doc.original&&!doc.binary&&!doc.title.includes('.'))body.innerHTML=markdown.render(doc.content||'');
  else{
    const paper=document.createElement('pre');paper.textContent=doc.content||'';body.append(paper);
  }
  if(!doc.original&&!doc.binary&&/\.(docx?|xlsx?|pptx?|pdf)$/i.test(doc.title)){const note=document.createElement('p');note.textContent='此旧文件保存为文本。可下载 Markdown，或在对话中生成 Office 原件。';body.append(note);}
  if(doc.note){const note=document.createElement('p');note.className='file-note';note.textContent=doc.note;body.append(note);}
  if(!doc.note&&!doc.content&&!body.querySelector('img'))body.textContent='此文件可下载后打开。';
  const download=dialog.querySelector('[data-download]');
  download.onclick=async()=>{
    download.disabled=true;
    try{await downloadDocument(doc,api);}
    catch(error){const message=document.createElement('p');message.textContent=error.message;body.append(message);}
    finally{download.disabled=false;}
  };
  dialog.showModal();dialog.querySelector('[data-close]').onclick=()=>dialog.close();
  dialog.querySelector('[data-print]').onclick=()=>window.print();
}

export async function downloadDocument(doc,api,progress=()=>{}){
  const parts=[];
  if(doc.binary)parts.push(bytesOf(doc.binary));
  else if(doc.original){
    const count=Math.ceil(doc.size/transferSize);
    for(let index=0;index<count;index++){
      const chunk=await api('personal',{action:'files.chunk',id:doc.id,index});
      parts.push(bytesOf(chunk.binary));progress(Math.round((index+1)*100/count));
    }
  }else parts.push(doc.content);
  const name=doc.title.replace(/[/\\]/g,'_');
  const filename=doc.original||doc.binary||/\.(md|txt|csv|json)$/i.test(name)?name:name+'.md';
  await saveBlob(new Blob(parts,{type:'application/octet-stream'}),filename);
}

export async function uploadDocument(api,file,progress=()=>{}){
  if(!file||!file.size||file.size>20*1024*1024)throw new Error('请选择 20 MiB 以内的非空文件。');
  progress(0);
  if(file.size<=680*1024){
    const result=await api('personal',{action:'files.upload',title:file.name,binary:await encodedBlob(file)});
    progress(100);return result;
  }
  const digest=await crypto.subtle.digest('SHA-256',await file.arrayBuffer());
  const sha256=Array.from(new Uint8Array(digest),b=>b.toString(16).padStart(2,'0')).join('');
  const {id,chunkSize}=await api('personal',{action:'files.begin',title:file.name,size:file.size,sha256});
  for(let offset=0;offset<file.size;offset+=chunkSize){
    const end=Math.min(offset+chunkSize,file.size);
    const body={action:'files.part',id,index:offset/chunkSize,binary:await encodedBlob(file.slice(offset,end))};
    try{await api('personal',body);}catch{await api('personal',body);}
    progress(Math.min(99,Math.round(end*100/file.size)));
  }
  const result=await api('personal',{action:'files.finish',id});progress(100);return result;
}
