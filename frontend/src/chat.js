import {initMentions} from './mentions.js';
import {sourcePreview} from './workspaces.js';
import {acceptSharedText} from './android-client.js';
import {assistantReply,merchantLinks,uploadDocument,openDocument} from './documents.js';
import {watchJob} from './account.js';

const $ = selector => document.querySelector(selector);
const sources = {web:'网页',routine:'后台任务',goal:'目标',wechat:'微信服务号',wecom:'企业微信',feishu:'飞书'};
const tools = {delegate_agents:'委派子 Agent',search_knowledge_base:'AgentCore Knowledge Base',create_office_file:'生成 Office 文件',save_memory:'保存长期记忆',recall_memories:'查找长期记忆',update_memory:'更正长期记忆',forget_memory:'删除长期记忆',search_documents:'搜索文件正文',aws_agentic:'AWS Agentic',create_artifact:'制作作品',suggest_merchant:'核对商户选项',list_agenda:'查看日程',find_free_slots:'查找空档',propose_event:'拟定日程',save_document:'保存文件',read_document:'阅读文件',list_documents:'查找文件',draft_email:'拟定邮件',draft_channel_message:'拟定应用消息',list_inbox:'读取邮件',web_fetch:'Web Fetch · 读取网页',read_webpage:'AgentCore Browser',search_web:'网页搜索',code_interpreter:'AgentCore Code Interpreter',list_capabilities:'查看工具与技能',read_skill:'阅读技能',skill_a_stock_data:'A 股行情技能 · a-stock-data',a_stock_quote:'查询 A 股行情',a_stock_kline:'查询 K 线'};
function element(tag,text,cls){
  const el=document.createElement(tag);
  el.textContent=text;
  if(cls)el.className=cls;
  return el;
}
function action(label,fn,cls='link'){
  const el=element('button',label,cls);el.type='button';el.onclick=fn;return el;
}

function progressText(state,progress={},created){
  const stages={delegating:'子 Agent 正在处理',starting:'正在启动助理',memory:'正在检索相关记忆',analysis:'正在分析',review:'正在整理工具结果',answering:'正在生成答复',saving:'正在保存答复'};
  const parts=[state==='queued'?'等待执行':stages[progress.stage]||'正在执行'];
  for(const a of progress.agents||[])parts.push(a.name+' · '+({running:'执行中',done:'已完成',failed:'失败'}[a.status]||a.status)+(a.tool?' · '+(tools[a.tool]||a.tool):''));
  if(progress.step)parts.push('第 '+progress.step+' 步');
  if(progress.tool)parts.push((progress.stage==='tool'?'正在调用：':'最近调用：')+(progress.toolLabel||tools[progress.tool]||progress.tool));
  if(progress.calls)parts.push('已调用工具 '+progress.calls+' 次');
  const seconds=Math.floor((Date.now()-Date.parse(String(created).replace(' ','T').replace(/([+-]\d{2})$/,'$1:00')))/1000);
  if(seconds>=0)parts.push('已用时 '+(seconds>=60?Math.floor(seconds/60)+' 分 ':'')+seconds%60+' 秒');
  return parts.join(' · ');
}

export async function initChat({user,api,navigate,addProposals,agenda}){
  const sessionKey='personal-dsh-session'+(user?'-'+user.id:'');
  const output=$('#chat-output'),input=$('#request'),status=$('#chat-status'),search=$('#thread-search');
  const list=$('#thread-list'),speak=$('#speak'),newChat=$('#new-chat');
  const request=(op,data={})=>api('conversations',{op,...data});
  let sid=null,transcriptVersion=0,indexVersion=0,older=null,more=null,refreshTimer,searchTimer,remoteStream;
  let historyLoading=false,remotePending=false,creating=false,composing=false,lastReply='';
  const modelSelect=$('#chat-model');
  let defaultModel='',activeModel='',changingModel=false;
  const modelNames=new Map();
  async function loadModels(){
    if(!user)return;
    try {
      const data=await request('models');
      if(!data.items.length)return;
      defaultModel=data.default;
      const groups=new Map();
      for(const m of data.items){
        if(!groups.has(m.provider)){
          const group=document.createElement('optgroup');group.label=m.provider;groups.set(m.provider,group);modelSelect.append(group);
        }
        modelNames.set(m.id,m.name);
        groups.get(m.provider).append(new Option(m.name+(m.id===defaultModel?'（默认）':''),m.id));
      }
      modelSelect.value=activeModel||defaultModel;modelSelect.parentElement.hidden=false;
    } catch(error){status.textContent='模型列表暂时无法加载。'+error.message;}
  }
  modelSelect.onchange=async()=>{
    const value=modelSelect.value,id=sid,previous=activeModel;
    changingModel=true;setControls();
    try{
      if(id)await request('model',{id,modelId:value});
      if(id===sid)activeModel=value;
    }catch(error){if(id===sid){modelSelect.value=previous||defaultModel;status.textContent=error.message;}}
    finally{changingModel=false;setControls();}
  };
  const sending=new Map(),titles=new Map(),unsent=new Map(),attachments=new Map();
  const initialId=sessionStorage.getItem(sessionKey)||(user&&localStorage.getItem(sessionKey));
  const mentions = user ? initMentions(input, api) : null;
  function setControls(){
    const blocked=changingModel||creating||composing||historyLoading||remotePending||sending.has(sid);
    modelSelect.disabled=blocked;
    if(blocked)mentions?.close();
    input.readOnly=blocked;$('#send-chat').disabled=blocked;newChat.disabled=creating||(!user&&sending.size>0);
    $('#choose-attachment').disabled=blocked;
    $('#chat-inbox').disabled=blocked;
  }
  function selectTitle(){
    $('#thread-title').textContent=sid?(titles.get(sid)||'助理对话'):'新会话';
    for(const row of list.children){
      const active=row.dataset.id===sid;
      row.classList.toggle('active',active);row.querySelector('button')?.setAttribute('aria-pressed',String(active));
    }
  }
  function renderRow(row){
    titles.set(row.id,row.title);
    const wrap=element('div','','thread-row');wrap.dataset.id=row.id;
    const btn=action('',async()=>{document.body.classList.remove('show-threads');await select(row.id);input.focus();},'thread-select');
    const date=new Date(row.created).toLocaleDateString(undefined,{month:'short',day:'numeric'});
    btn.append(element('strong',row.title),element('small',(sources[row.source]||'网页')+' · '+date));
    const rename=action('改名',async()=>{
      const title=window.prompt('会话标题',titles.get(row.id))?.trim();if(!title)return;
      try{await request('rename',{id:row.id,title});titles.set(row.id,title);await loadIndex();}
      catch(error){$('#thread-status').textContent=error.message;}
    },'link thread-rename');rename.setAttribute('aria-label','重命名会话');
    const remove=action('删除',async()=>{
      if(!window.confirm('删除「'+titles.get(row.id)+'」及其聊天记录？个人文件和长期记忆会保留。'))return;
      try{
        await request('delete',{id:row.id});
        if(sid===row.id){await select(null);input.value='';}
        unsent.delete(row.id);attachments.delete(row.id);titles.delete(row.id);await loadIndex();
      }catch(error){$('#thread-status').textContent=error.message;}
    },'link thread-delete');remove.setAttribute('aria-label','删除会话 '+row.title);
    wrap.append(btn,rename,remove);return wrap;
  }
  async function loadIndex(append=false){
    if(!user)return [];
    const version=++indexVersion;
    $('#more-threads').disabled=true;
    try{
      const result=await request('list',{search:search.value.trim(),before:append?more:null});
      if(version!==indexVersion)return [];
      if(!append)list.replaceChildren();
      const known=new Set([...list.children].map(row=>row.dataset.id));
      for(const row of result.items)if(!known.has(row.id))list.append(renderRow(row));
      more=result.next;$('#more-threads').hidden=!more;
      $('#thread-status').textContent=list.childElementCount?'':search.value?'没有匹配的会话。':'发送第一条消息或新建会话后，可在这里继续。';
      selectTitle();return result.items;
    }catch(error){if(version===indexVersion)$('#thread-status').textContent=error.message;return [];}
    finally{if(version===indexVersion)$('#more-threads').disabled=false;}
  }
  function updatePending(item,job,created){
    const message=item.querySelector('.chat-progress'),preview=item.querySelector('.chat-preview');
    if(!message||!preview)return;
    const follow=output.scrollHeight-output.scrollTop-output.clientHeight<50;
    if(job.reconnecting)message.textContent='连接中断，正在重新连接这次答复…';
    else{
      const progress=job.result?.progress;
      const label=progressText(job.status,progress,job.created||created);
      if(message.textContent!==label)message.textContent=label;
      const text=progress?.preview||'';
      if(preview.textContent!==text)preview.textContent=text;
      preview.hidden=!text;
    }
    if(follow&&item.isConnected)output.scrollTop=output.scrollHeight;
  }
  function turn(prompt,result={},state='done',created){
    const item=element('article','','chat-turn');
    const marker=/\n\n附件（我的文件）：([0-9a-f-]{36}) (.+)\n请用 read_document 阅读这个文件。$/u.exec(prompt);
    const bubble=element('p',marker?prompt.slice(0,marker.index):prompt,'user-message');
    if(marker&&user){
      bubble.append(document.createElement('br'),action('附件 · '+marker[2],async()=>{
        try{openDocument(await api('personal',{action:'files.read',id:marker[1]}),api);}
        catch(error){status.textContent=error.message;}
      }));
    }
    item.append(bubble);
    if(state!=='done'){
      const message=element('p',state==='failed'?(result.error||'本次请求失败。'):progressText(state,result.progress,created),state==='failed'?'warning':'chat-progress');
      message.setAttribute('role','status');item.append(message);
      if(state!=='failed'){
        const preview=element('div','','answer chat-preview');
        preview.setAttribute('aria-live','off');preview.hidden=true;
        item.append(preview);
        updatePending(item,{status:state,result},created);
      }
      return item;
    }
    const answer=element('div','','answer');answer.append(assistantReply(result));
    if(result.model)answer.append(element('small','模型 · '+(modelNames.get(result.model)||result.model)));
    if(result.tools?.length){
      const counts=new Map();
      for(const name of result.tools)counts.set(name,(counts.get(name)||0)+1);
      const labels=[...counts].map(([name,count])=>(result.toolLabels?.[name]||tools[name]||name)+(count>1?' × '+count:'')+
        (result.toolIssues?.includes(name)?'（含未完成调用）':''));
      answer.append(element('small','本轮调用：'+labels.join(' · ')));
    }
    function fileSource(doc) {
      return action('来源 · '+doc.title,async()=>{
        try{openDocument(await api('personal',{action:'files.read',id:doc.id}),api);}catch(error){status.textContent=error.message;}
      },'plain');
    }
    for(const child of result.agents||[]){
      const detail=element('details','','child-result');
      detail.append(element('summary',child.name+' · '+(child.status==='done'?'已完成':'失败')));
      if(child.tools?.length)detail.append(element('small',child.tools.map(t=>child.toolLabels?.[t]||tools[t]||t).join(' · ')));
      if(child.status==='done')detail.append(assistantReply({reply:child.reply,sources:child.sources||[]}));
      else detail.append(element('p',child.error||'执行失败。'));
      for(const doc of child.documentSources||[])detail.append(fileSource(doc));
      answer.append(detail);
    }
    merchantLinks(answer,result.merchants);item.append(answer);
    const actions=element('div','','turn-actions');
    for(const doc of result.documentSources||[])actions.append(fileSource(doc));
    for(const ref of result.projectSources||[])actions.append(action(ref.label+' · '+ref.title+' · v'+ref.version,async()=>{
      try{await sourcePreview(api,ref);}catch(error){status.textContent=error.message;}
    },'plain'));
    for(const doc of result.documents||[])actions.append(action('打开 · '+doc.title,async()=>{
      try{openDocument(await api('personal',{action:'files.read',id:doc.id}),api);}catch(error){status.textContent=error.message;}
    },'plain'));
    if(result.memoryWarning)item.append(element('small',result.memoryWarning,'warning'));
    if(result.tools?.some(t=>['save_memory','update_memory','forget_memory'].includes(t)))actions.append(action('查看个人记忆',()=>navigate('memory'),'plain'));
    if(result.drafts?.length)actions.append(action('核对日程草稿',()=>{addProposals(result.drafts);navigate('calendar');},'plain'));
    if(result.emails?.length||result.messages?.length)actions.append(action('核对外发草稿',()=>navigate('mail'),'plain'));
    if(actions.childElementCount)item.append(actions);
    return item;
  }
  function followRemote(job,node,id){
    const controller=new AbortController();
    remoteStream=controller;
    watchJob(job.id.slice(2),next=>updatePending(node,next,job.created),controller.signal)
      .then(()=>{if(!controller.signal.aborted&&sid===id)return readThread();})
      .catch(error=>{
        if(controller.signal.aborted||sid!==id)return;
        status.textContent=error.message;
        refreshTimer=setTimeout(()=>readThread(),2000);
      });
  }
  async function readThread(append=false){
    if(!user||!sid)return;
    const version=++transcriptVersion,id=sid;
    clearTimeout(refreshTimer);
    if(append)$('#older-turns').disabled=true;
    try{
      const page=await request('messages',{id,before:append?older:null});
      if(version!==transcriptVersion||id!==sid)return;
      if(!append&&!changingModel){activeModel=page.modelId||defaultModel;modelSelect.value=activeModel;}
      if(status.textContent==='会话连接中断，正在重新加载记录…')status.textContent='';
      const followBottom=!output.childElementCount||output.scrollHeight-output.scrollTop-output.clientHeight<50;
      const items=page.items.slice().reverse(),fragment=document.createDocumentFragment();
      const active=!append&&sending.get(id);
      let pending=null,activeFound=false;
      for(const m of items){
        const item=turn(m.prompt,m.result||{},m.status,m.created);
        fragment.append(item);
        if(m.id==='j-'+active?.requestId){
          activeFound=true;active.node=item;
          if(active.latest)updatePending(item,active.latest,m.created);
        }
        if(m.id.startsWith('j-')&&['queued','running'].includes(m.status))pending={job:m,node:item};
      }
      older=page.next;$('#older-turns').hidden=!older;
      if(append){
        const height=output.scrollHeight;output.prepend(fragment);output.scrollTop+=output.scrollHeight-height;
      }else{
        remoteStream?.abort();remoteStream=null;
        remotePending=items.some(m=>['queued','running'].includes(m.status));
        if(active&&!activeFound&&items.at(-1)?.prompt!==active.prompt){
          active.node=turn(active.prompt,{},'queued',active.created);
          if(active.latest)updatePending(active.node,active.latest,active.created);
          fragment.append(active.node);
        }
        output.replaceChildren(fragment);if(followBottom)output.scrollTop=output.scrollHeight;
        const latest=items.filter(m=>m.result?.reply).at(-1);
        lastReply=latest?.result.reply||'';speak.hidden=!lastReply||!window.speechSynthesis;
        if(pending&&!active)followRemote(pending.job,pending.node,id);
      }
    }catch(error){
      if(version===transcriptVersion){
        if(error.message.includes("会话不存在")){await select(null);await loadIndex();return;}
        status.textContent=error.message;
        if(!append&&!sending.has(id)&&(remotePending||error instanceof TypeError||error.name==='AbortError'||error.status>=500)){
          status.textContent='会话连接中断，正在重新加载记录…';refreshTimer=setTimeout(()=>readThread(),3000);
        }
      }
    }
    finally{if(version===transcriptVersion){historyLoading=false;$('#older-turns').disabled=false;setControls();}}
  }
  async function select(id){
    mentions?.close();
    if(sid!==id){unsent.set(sid,input.value);input.value=unsent.get(id)||'';}
    sid=id;transcriptVersion++;clearTimeout(refreshTimer);remoteStream?.abort();remoteStream=null;
    remotePending=false;historyLoading=Boolean(user&&id);lastReply='';speak.hidden=true;
    window.speechSynthesis?.cancel();status.textContent='';output.replaceChildren();$('#older-turns').hidden=true;
    if(id){sessionStorage.setItem(sessionKey,id);if(user)localStorage.setItem(sessionKey,id);}
    else {sessionStorage.removeItem(sessionKey);if(user)localStorage.removeItem(sessionKey);activeModel=defaultModel;modelSelect.value=activeModel;}
    showAttachment();selectTitle();setControls();await readThread();
  }
  async function newSession(){
    if(creating)return;
    creating=true;setControls();
    try{
      const row=user?await request('create'):{id:null,title:'新会话'};
      if(row.id)titles.set(row.id,row.title);
      search.value='';await select(row.id);input.value='';unsent.delete(row.id);
      await loadIndex();document.body.classList.remove('show-threads');input.focus();
    }catch(error){status.textContent=error.message;}
    finally{creating=false;setControls();}
  }
  function showAttachment(){
    const chip=$('#chat-attachment'),file=attachments.get(sid);
    chip.hidden=!file;chip.replaceChildren();
    if(file)chip.append(document.createTextNode(file.title+' '),action('移除附件',()=>{attachments.delete(sid);showAttachment();}));
  }
  document.addEventListener('workspace:attach',async e=>{
    navigate('chat');if(input.readOnly)await newSession();
    attachments.set(sid,{id:e.detail.id,title:e.detail.title.replace(/[\r\n]/g,' ')});showAttachment();input.focus();
  });
  $('#choose-attachment').onclick=()=>$('#attach-file').click();
  $('#attach-file').onchange=async e=>{
    const file=e.target.files[0],id=sid;e.target.value='';if(!file)return;
    composing=true;setControls();status.textContent='正在保存文件…';
    try{
      const doc=await uploadDocument(api,file,p=>{if(sid===id)status.textContent='正在保存文件 '+p+'%';});attachments.set(id,{id:doc.id,title:file.name.replace(/[\r\n]/g,' ')});
      if(sid===id){showAttachment();status.textContent='文件已保存，可在此提问。';input.focus();}
    }catch(error){if(sid===id)status.textContent=error.message;}
    finally{composing=false;setControls();}
  };
  newChat.onclick=newSession;
  $('#show-history').onclick=()=>{
    if(document.body.dataset.view!=='chat'){document.body.classList.add('show-threads');navigate('chat');}
    else document.body.classList.toggle('show-threads');
    loadIndex();requestAnimationFrame(()=>{if($('#thread-panel').offsetWidth)search.focus();});
  };
  $('#reload-threads').onclick=()=>loadIndex();$('#more-threads').onclick=()=>loadIndex(true);
  $('#older-turns').onclick=()=>readThread(true);
  search.oninput=()=>{indexVersion++;clearTimeout(searchTimer);searchTimer=setTimeout(()=>loadIndex(),180);};
  document.addEventListener('workspace:compose',async e=>{
    navigate('chat');if(input.readOnly)await newSession();input.value=e.detail;input.focus();
  });
  document.addEventListener('workspace:resume',async e=>{
    navigate('chat');await select(e.detail);await loadIndex();input.focus();
  });
  document.addEventListener('workspace:view',e=>{if(user&&e.detail==='chat')loadIndex();});
  window.addEventListener('focus',()=>{if(user&&document.body.dataset.view==='chat'){loadIndex();if(sid&&!sending.has(sid))readThread();}});
  for(const b of document.querySelectorAll('[data-prompt]'))b.onclick=()=>{if(!input.readOnly){input.value=b.dataset.prompt;input.focus();}};
  $('#chat-inbox').onclick=async()=>{
    if(input.readOnly)return;
    const id=sid;
    composing=true;setControls();status.textContent='正在同步邮箱…';
    try{
      const {value}=await api('mail',{op:'sync'});
      if(sid!==id)return;
      status.textContent='已同步 '+value.length+' 封最近邮件。';
      input.value='请整理刚同步的邮件，按优先级列出待办、截止日期和需要回复的事项。';
      composing=false;setControls();$('#chat-form').requestSubmit();
    }catch(error){if(sid===id){status.replaceChildren(document.createTextNode(error.message+' '),action('打开邮箱设置',()=>navigate('mail')));}}
    finally{composing=false;setControls();}
  };
  const Recognition=window.SpeechRecognition||window.webkitSpeechRecognition;
  if(Recognition){
    const mic=$('#dictate');mic.hidden=false;
    mic.onclick=()=>{if(input.readOnly)return;const id=sid,rec=new Recognition();rec.lang='zh-CN';
      rec.onresult=e=>{if(sid===id&&!input.readOnly){input.value+=(input.value?' ':'')+e.results[0][0].transcript;input.focus();}};
      rec.onend=()=>{mic.disabled=false;};rec.onerror=()=>{status.textContent='语音输入未完成，可重新录音。';};rec.start();mic.disabled=true;
    };
  }
  speak.onclick=()=>{speechSynthesis.cancel();const voice=new SpeechSynthesisUtterance(lastReply);voice.lang='zh-CN';speechSynthesis.speak(voice);};
  input.onkeydown=e=>{if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)&&!e.isComposing&&!input.readOnly){e.preventDefault();$('#chat-form').requestSubmit();}};
  $('#chat-form').onsubmit=async e=>{
    e.preventDefault();
    const question=input.value.trim(),attachment=attachments.get(sid),originalId=sid;
    if(!question||input.readOnly)return;
    const prompt=attachment?question+'\n\n附件（我的文件）：'+attachment.id+' '+attachment.title+'\n请用 read_document 阅读这个文件。':question;
    if(prompt.length>12000){status.textContent='消息含附件引用超过 12000 字，请缩短正文。';return;}
    if(user&&!sid){
      creating=true;setControls();
      try{const row=await request('create',activeModel?{modelId:activeModel}:{});titles.set(row.id,row.title);await select(row.id);}
      catch(error){status.textContent=error.message;return;}
      finally{creating=false;setControls();}
    }
    const id=sid,flight={prompt,created:new Date().toISOString(),requestId:crypto.randomUUID()};transcriptVersion++;
    attachments.delete(originalId);showAttachment();sending.set(id,flight);setControls();input.value='';unsent.delete(id);status.textContent='';
    flight.node=turn(prompt,{},'queued',flight.created);output.append(flight.node);output.scrollTop=output.scrollHeight;
    try{
      const args={prompt,sessionId:id,timeZone:Intl.DateTimeFormat().resolvedOptions().timeZone};
      if(attachment)args.attachmentId=attachment.id;
      let result;
      if(user)result=await api('assistant',{...args,requestId:flight.requestId},job=>{
        flight.latest=job;
        if(sid===id)updatePending(flight.node,job,flight.created);
      });
      else{
        args.agenda=await agenda();
        const r=await fetch('/api/assistant',{method:'POST',headers:{'Content-Type':'application/json','X-Assistant-Token':$('#access-token').value},body:JSON.stringify(args)});
        result=await r.json();if(!r.ok||result.error)throw new Error(result.error||'AI 服务暂时不可用。');
      }
      if(sid===id){
        if(!user){sid=result.sessionId;sessionStorage.setItem(sessionKey,sid);}
        const follow=output.scrollHeight-output.scrollTop-output.clientHeight<50;
        flight.node.replaceWith(turn(prompt,result));lastReply=result.reply;speak.hidden=!window.speechSynthesis;
        addProposals(result.drafts||[]);if(follow)output.scrollTop=output.scrollHeight;
      }
    }catch(error){
      if(attachment)attachments.set(id,attachment);
      if(sid===id){showAttachment();status.textContent=error.message;input.value=question;flight.node.replaceWith(turn(prompt,{error:error.message},'failed'));}
      else unsent.set(id,question);
    }finally{
      sending.delete(id);setControls();
      if(user){if(sid===id)await readThread();await loadIndex();}
    }
  };
  historyLoading=Boolean(user);setControls();
  const [rows]=await Promise.all([user?loadIndex():[],loadModels()]);
  await select(initialId||rows[0]?.id||null);
  if(user)acceptSharedText(async text=>{
    navigate('chat');
    if(input.value.trim()||input.readOnly)await newSession();
    input.value=input.value ? input.value+'\n'+text : text;
    input.focus();
  });
}
