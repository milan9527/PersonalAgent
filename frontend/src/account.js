import { navigate, resourceViews } from './shell.js';
import {agentsView} from './agents.js';
import {projectsView,briefsView} from './workspaces.js';
import {renderCapabilities} from './capabilities.js';
import { renderChannels } from './channels.js';
import {noticesView, routineView, showRoutine} from './notifications.js';
import {openDocument,downloadDocument,merchantLinks,assistantReply,uploadDocument} from './documents.js';
async function request(path, body, polling=false) {
  const controller=new AbortController();
  const timeout=polling?setTimeout(()=>controller.abort(),30000):null;
  try{
    const res=await fetch('/api/'+path,{method:'POST',credentials:'same-origin',signal:controller.signal,
      headers:{'Content-Type':'application/json','X-Personal-Request':'1'},body:JSON.stringify(body)});
    if(res.status===401 && path!=='login'){location.reload();throw new Error('请重新登录。');}
    const result=await res.json().catch(()=>{throw Object.assign(new Error('未收到完整的服务响应。'),{status:res.ok?502:res.status});});
    if(!res.ok||result.error)throw Object.assign(new Error(result.error||'请求失败。'),{status:res.status});
    return result;
  }finally{clearTimeout(timeout);}
}

const pause=delay=>new Promise(resolve=>setTimeout(resolve,delay));
const retryable=error=>error instanceof TypeError||error.name==='AbortError'||error.status===429||error.status>=500;

async function readUpdates(body, consume, signal){
  const response=await fetch('/api/job-stream',{method:'POST',credentials:'same-origin',signal,
    headers:{'Content-Type':'application/json','X-Personal-Request':'1','Accept':'text/event-stream'},
    body:JSON.stringify(body)});
  if(response.status===401){location.reload();throw new Error('请重新登录。');}
  if(!response.ok||!response.headers.get('Content-Type')?.includes('text/event-stream')||!response.body){
    await response.body?.cancel();
    return;
  }
  const reader=response.body.getReader(),decoder=new TextDecoder();
  let buffer='';
  try{
    for(;;){
      const chunk=await reader.read();
      if(chunk.done)return;
      buffer+=decoder.decode(chunk.value,{stream:true});
      let end;
      while((end=buffer.indexOf('\n\n'))!==-1){
        const frame=buffer.slice(0,end);buffer=buffer.slice(end+2);
        if(!frame.startsWith('data: '))continue;
        const update=JSON.parse(frame.slice(6));
        if(consume(update))return update;
      }
    }
  }finally{await reader.cancel().catch(()=>{});}
}

export async function watchJob(id, onProgress, signal){
  let delay=1200;
  while(!signal?.aborted){
    let job;
    try{job=await readUpdates({id},update=>{
      if(update.status==='done'||update.status==='failed')return true;
      onProgress?.(update);
    },signal);}
    catch(error){
      if(signal?.aborted)return;
      if(!retryable(error))throw error;
    }
    if(signal?.aborted)return;
    if(!job){
      try{job=await request('job',{id},true);delay=1200;}
      catch(error){
        if(!retryable(error))throw error;
        onProgress?.({reconnecting:true});
        delay=Math.min(delay*2,8000);
      }
      if(signal?.aborted)return;
      if(job&&!['done','failed'].includes(job.status))onProgress?.(job);
    }
    if(job?.status==='done')return job.result;
    if(job?.status==='failed')throw new Error(job.result?.error||'任务失败。');
    await pause(delay);
  }
}

async function watchNotifications(consume){
  for(;;){
    try{
      let received=false;
      await readUpdates({notifications:true},update=>{received=true;consume(update);});
      if(received){await pause(700);continue;}
    }catch{}
    try{consume(await request('notifications',{op:'status'},true));}catch{}
    await pause(8000);
  }
}

export async function api(path,body={},onProgress){
  // Retries address an existing job or an idempotent chat submission.
  async function waitForResponse(endpoint,payload){
    let delay=1200;
    for(;;){
      try{return await request(endpoint,payload,true);}
      catch(error){
        if(!retryable(error))throw error;
        onProgress?.({reconnecting:true});
        await pause(delay);
        delay=Math.min(delay*2,8000);
      }
    }
  }
  const result=path==='assistant'&&body.requestId?await waitForResponse(path,body):await request(path,body);
  if(!result.job)return result;
  if(path==='assistant')return watchJob(result.job,onProgress);
  for(;;){
    await pause(1200);
    const job=await waitForResponse('job',{id:result.job});
    if(job.status==='done')return job.result;
    if(job.status==='failed')throw new Error(job.result?.error||'任务失败。');
    onProgress?.(job);
  }
}

export function cloudStore() {
  async function store(kind,op,extra={}) { return (await api('store',{kind,op,...extra})).value; }
  return {getAll:kind=>store(kind,'all'),get:async(kind,key)=>(await store(kind,'get',{key}))??undefined,
    delete:(kind,key)=>store(kind,'delete',{key}),add:(kind,value)=>store(kind,'add',{value}),
    put:(kind,value,key)=>store(kind,'put',{key,value})};
}

const $ = s=>document.querySelector(s);
function el(tag,text) { const e=document.createElement(tag);e.textContent=text;return e; }
function episodeText(row) {
  if(row.category!=='episodes'||row.origin!=='auto')return row.text;
  let data;
  try{data=JSON.parse(row.text);}catch{return row.text;}
  if(!data||typeof data!=='object')return row.text;
  const fields=[data.situation,data.intent,data.justification,data.reflection,data.title,data.use_cases,data.hints];
  return fields.filter(value=>typeof value==='string'&&value.trim()).join('\n\n')||row.text;
}
function button(text,handler) {const b=el('button',text);b.className='plain';b.type='button';b.onclick=act(handler);return b;}
function act(handler) {
  return async e=>{e?.preventDefault(); const b=e?.submitter || (e?.currentTarget?.tagName==='BUTTON' ? e.currentTarget : null);
    if(b)b.disabled=true;
    try { await handler(e); } catch(error) {($(document.body.classList.contains('signed-out')?'#login-error':'#account-status')).textContent=error.message;}
    finally{if(b)b.disabled=false;}
  };
}
export function accounts(user,addDrafts) {
  $('#account-status').hidden=false;
  if(!user) {
    document.body.classList.remove('booting');document.body.classList.add('signed-out');$('main').hidden=true;$('#login').hidden=false;
    $('#login-form').onsubmit=act(async()=>{await api('login',{username:$('#username').value,password:$('#password').value});location.reload();});
    return;
  }
  $('#account-name').textContent=user.username;$('#account-menu').hidden=false;
  $('#logout').onclick=act(async()=>{await api('logout');sessionStorage.clear();location.reload();});
  $('#personal').hidden=false;$('#admin-nav').hidden=!user.admin;
  $('#new-user').onsubmit=act(async e=>{const data=Object.fromEntries(new FormData(e.target));await api('users',data);e.target.reset();$('#account-status').textContent='账号已创建。';});
  const briefNotice=$('#brief-alert'),briefKey='personal-brief-seen-'+user.id;
  async function notifyBrief(){
    if(document.hidden)return;
    try{
      const {latest}=await api('briefs',{op:'status'});
      if(latest&&document.body.dataset.view==='briefs')localStorage.setItem(briefKey,latest.created);
      briefNotice.hidden=!latest||localStorage.getItem(briefKey)===latest.created;
      if(latest){
        const label=latest.day+' 晨报';
        briefNotice.querySelector('span').textContent=label;
        briefNotice.setAttribute('aria-label','查看 '+label);
      }
    }catch{briefNotice.hidden=true;}
  }
  notifyBrief();setInterval(notifyBrief,60000);
  const panel=$('#resource-panel');
  const feedback=$('#resource-feedback');
  let selected=null, revision=0, findItem=null;
  const bell=$('#notifications-open'), noticeNav=$('#notifications-nav');
  const badges=[$('#notifications-unread'),$('#notifications-nav-unread')];
  const toast=$('#notification-toast'), announcement=$('#notification-announcement');
  let notificationState,toastTimer;
  function dismissToast(){
    clearTimeout(toastTimer);
    toast.hidden=true;
  }
  function expireToast(){
    clearTimeout(toastTimer);
    if(!toast.contains(document.activeElement))toastTimer=setTimeout(dismissToast,9000);
  }
  $('#dismiss-notification-toast').onclick=()=>{
    dismissToast();
    bell.focus();
  };
  toast.addEventListener('focusin',()=>clearTimeout(toastTimer));
  toast.addEventListener('focusout',event=>{
    if(!toast.contains(event.relatedTarget))toastTimer=setTimeout(dismissToast,9000);
  });
  function updateNotifications(state){
    if(notificationState&&BigInt(state.latest)<BigInt(notificationState.latest))return false;
    notificationState=state;
    const label=state.unread?'个人通知，'+state.unread+' 条未读':'个人通知';
    for(const entry of [bell,noticeNav])entry.setAttribute('aria-label',label);
    for(const badge of badges){
      badge.hidden=!state.unread;
      badge.textContent=state.unread>99?'99+':String(state.unread);
    }
    return true;
  }
  bell.hidden=false;
  watchNotifications(state=>{
    const arrived=notificationState&&BigInt(state.latest)>BigInt(notificationState.latest);
    const changed=arrived||notificationState&&notificationState.unread!==state.unread;
    if(!updateNotifications(state))return;
    if(arrived&&state.unread&&selected!=='notifications'){
      toast.hidden=false;
      announcement.textContent='收到新的个人通知，当前有 '+state.unread+' 条未读。';
      expireToast();
    }else if(!state.unread)dismissToast();
    if(changed&&selected==='notifications')show('notifications',true);
    if(arrived&&selected==='routines')show('routines',true);
  });
  const openRoutine=id=>showRoutine(id,api,watchJob);
  async function startRoutine(data){
    const result=await api('routines',{...data,requestId:crypto.randomUUID(),zone:Intl.DateTimeFormat().resolvedOptions().timeZone});
    if(selected==='routines')show('routines',true);
    await openRoutine(result.runId);
  }
  const queries={files:'',memory:''};
  document.addEventListener('workspace:find',e=>{findItem=e.detail;});
  function revealResult(which){
    if(findItem?.id!==which)return;
    const target=[...document.querySelectorAll('#personal article strong')].find(el=>el.textContent===findItem.label);
    findItem=null;
    if(target)requestAnimationFrame(()=>{target.setAttribute('tabindex','-1');target.focus();target.scrollIntoView({block:'center'});});
  }

  async function show(which, quiet=false) {
    if(document.body.dataset.view!==which)return;
    const n=++revision; selected=which; if(!quiet)panel.replaceChildren();
    $('#library-search').hidden=!Object.hasOwn(queries,which);
    if(Object.hasOwn(queries,which)){
      $('#library-query').value=queries[which];
      $('#library-search-label').textContent=which==='files'?'搜索文件名和正文':'搜索记忆内容';
    }
    $('#admin-box').hidden=which!=='admin'||!user.admin;
    $('#channel-center').hidden=$('#channel-mail').hidden=which!=='channels';
    $('#goal-form').hidden=which!=='goals';
    $('#file-form').hidden=which!=='files';$('#mail-box').hidden=which!=='mail';$('#memory-controls').hidden=which!=='memory';$('#routine-form').hidden=which!=='routines';
    if(!quiet)feedback.textContent='正在读取…';
    try {
      if(which==='admin'){feedback.textContent='';return;}
      if(which==='agents')return await agentsView(panel,feedback,api,button,()=>revision===n,()=>show(which));
      if(which==='projects'||which==='briefs'){
        if(which==='briefs')notifyBrief();
        return await (which==='projects'?projectsView:briefsView)(panel,feedback,api,button,()=>revision===n,()=>show(which));
      }
      if(which==='capabilities'){
        const name=findItem?.id===which?findItem.label:null;
        findItem=null;
        await renderCapabilities(panel,feedback,api,()=>n===revision,name);
        return;
      }
      if(which==='notifications'){
        return await noticesView(panel,feedback,api,openRoutine,updateNotifications,button,()=>n===revision,()=>show(which,true));
      }
      if(which==='routines'){
        const result=await api('routines',{op:'list'});
        if(n!==revision)return;
        routineView(panel,feedback,result,button,api,openRoutine,startRoutine,()=>show(which,true));
        return;
      }
      if(which==='channels'){
        await renderChannels($('#channel-center'),api,user.admin);
        if(n!==revision)return;
        feedback.textContent='';revealResult(which);return;
      }
      const result=which==='files'||which==='memory'?await api('personal',which==='files'&&queries.files?{action:'files.search',text:queries.files}:{action:which+'.list'}):await api(which,which==='mail'?{op:'list'}:{});
      if(n!==revision)return;
      const rows=result.files||result.records?.filter(r=>(!$('#memory-kind').value||(r.category||'preferences')===$('#memory-kind').value)&&r.text.toLocaleLowerCase().includes(queries.memory.toLocaleLowerCase()))||result.items||result.value?.outbox||[];
      if(which==='mail') {
        $('#ms-admin').hidden=!user.admin;
        setMailMode(result.value?.microsoftConfigured);
        $('#mail-sync').disabled=!result.value?.account;$('#mail-disconnect').hidden=!result.value?.account;
        $('#calendar-link').hidden=result.value?.account?.provider!=='icloud';
      }
      feedback.textContent=which==='mail'?(result.value?.account?'已连接 '+result.value.account.address:'连接后可同步邮件，并审核助理拟定的发件。'):(rows.length?'':'暂无记录。');
      if(which==='files'||which==='memory'){
        feedback.textContent=rows.length?('共 '+rows.length+(which==='files'?' 个文件':' 条记忆')):queries[which]?'没有匹配结果。':which==='files'?'上传文件或在对话中生成文档后，可在此查找。':'普通对话会自动形成偏好、事实和情节记忆。提取完成后会显示在这里。';
      }
      if(which==='mail'){
        const names={wechat:'微信服务号',wecom:'企业微信',feishu:'飞书'};
        const states={pending:'等待投递',sending:'投递中',sent:'平台已接受',unconfirmed:'投递结果待核实',revoked:'绑定已变更，投递已取消',rejected:'已拒绝'};
        const drafts=await api('channel-drafts');
        if(n!==revision)return;
        if(drafts.items.length)panel.append(el('h3','应用消息草稿'));
        for(const draft of drafts.items){
          const card=el('article','');card.className='resource-card';
          card.append(el('strong','发往我的'+names[draft.channel]),el('p',draft.body));
          if(draft.status==='draft'){
            const change=async op=>{
              try{await api('channel-drafts',{op,id:draft.id});await show('mail');}
              catch(error){feedback.replaceChildren(document.createTextNode(error.message+' '),button('打开应用连接',()=>navigate('channels')));}
            };
            card.append(button('确认发送到我的'+names[draft.channel],()=>change('approve')),button('拒绝消息草稿',()=>change('reject')));
          }else {card.append(el('small',states[draft.status]||draft.status));if(['pending','sending'].includes(draft.status))card.dataset.pending='true';}
          panel.append(card);
        }
        if(result.value?.inbox?.length) {
          panel.append(el('h3','最近同步的邮件'));
          for(const message of result.value.inbox){
            const card=el('details','');card.className='resource-card';
            card.append(el('summary',message.subject||'（无主题）'),el('small',message.from+' · '+message.date));
            const text=el('p',message.body||'此邮件没有可显示的纯文本摘要。');text.className='mail-preview';card.append(text);
            card.append(button('起草回复',()=>document.dispatchEvent(new CustomEvent('workspace:compose',{detail:'请读取我最近同步的邮件，找到来自 '+message.from+'、主题为「'+message.subject+'」的邮件，结合原文帮我起草回复，供我审核。'}))));
            panel.append(card);
          }
        }
        if(rows.length)panel.append(el('h3','邮件草稿与发件记录'));
      }
      for(const row of rows){
        const card=el('article','');card.className='resource-card';
        if(which==='mail') {
          card.append(el('strong',row.subject),el('p','收件人：'+row.to),el('p',row.body));
          if(row.status==='draft') card.append(button('确认发送这封邮件',async()=>{await api('mail',{op:'send',id:row.id});await show(which);}),button('拒绝草稿',async()=>{await api('mail',{op:'reject',id:row.id});await show(which);}));
          else card.append(el('small',({rejected:'已拒绝',sent:'已发送',sending:'发送中，请勿重复操作',unconfirmed:'投递状态未知，请核对邮箱'})[row.status]));
        } else if(which==='files') {
          const read=()=>api('personal',{action:'files.read',id:row.id});
          const size=row.size<1024?row.size+' B':row.size<1048576?Math.ceil(row.size/1024)+' KiB':(row.size/1048576).toFixed(1)+' MiB';
          card.append(el('strong',row.title),el('small',size+' · '+new Date(row.updated).toLocaleDateString()));
          if(row.snippet)card.append(el('p',row.snippet));
          card.append(button('打开',async()=>openDocument(await read(),api)),
            button('在对话中使用',()=>document.dispatchEvent(new CustomEvent('workspace:attach',{detail:row}))),
            button('下载',async()=>downloadDocument(await read(),api,p=>{if(selected==='files')feedback.textContent='已下载 '+p+'%';})),button('删除文件',async()=>{
              if(window.confirm('删除文件「'+row.title+'」？')){await api('personal',{action:'files.delete',id:row.id});await show('files');}}));
        } else if(which==='goals') {
          card.append(el('strong',row.title),el('small',row.complete?' · 已完成':' · 进行中'));
          row.steps.forEach((step,index)=>{
            const label=el('label',''),check=document.createElement('input');
            check.type='checkbox';check.checked=step.done;
            check.onchange=act(async()=>{await api('goals',{op:'step',id:row.id,index,done:check.checked});await show(which);});
            label.className='goal-step';label.append(check,document.createTextNode(step.text));card.append(label);
            if(step.outcome)card.append(el('p',step.outcome));
            if(step.sessionId)card.append(button('查看本步会话',()=>document.dispatchEvent(new CustomEvent('workspace:resume',{detail:step.sessionId}))));
          });
          const next=row.steps.find(step=>!step.done);
          if(next&&!row.complete)card.append(next.status==='review'?el('small','核对本步成果后勾选完成，即可继续。'):button(next.job?'继续当前步骤':'推进下一步',async()=>{await api('goals',{op:'advance',id:row.id,zone:Intl.DateTimeFormat().resolvedOptions().timeZone});await show(which);}));
          if(row.review)card.append(el('p',row.review));
          card.append(button('请助理给出下一步建议',async()=>{feedback.textContent='正在参考目标、进度和日程…';
            await api('goals',{op:'review',id:row.id,zone:Intl.DateTimeFormat().resolvedOptions().timeZone});await show(which);}),
            button(row.complete?'重新开始':'标为完成',async()=>{await api('goals',{op:'complete',id:row.id,done:!row.complete});await show(which);}),
            button('定期跟进',()=>{$('#routine-prompt').value='跟进目标「'+row.title+'」。请查阅我的日程，给出本周可执行的一个建议。';
              $('#routine-repeat').value='7';navigate('routines');requestAnimationFrame(()=>$('#routine-time').focus());}),
            button('移除目标',async()=>{if(confirm('移除目标「'+row.title+'」？')){await api('goals',{op:'remove',id:row.id});await show(which);}}));
        } else if(which==='memory') {
          const origin={chat:'对话中保存',manual:'手动保存',auto:'自动提取'}[row.origin]||'已保存';
          const content=episodeText(row);
          if(row.sourceSession)card.append(button('打开来源会话',()=>document.dispatchEvent(new CustomEvent('workspace:resume',{detail:row.sourceSession}))));
          const related=row.topics?.length?rows.filter(other=>other.id!==row.id&&other.category==='preferences'&&other.text!==row.text&&other.topics?.some(t=>row.topics.includes(t))):[];
          if(related.length){const details=el('details','');details.append(el('summary','核对同类偏好'));for(const other of related){
              details.append(el('p',other.text),button('保留本条，移除这条旧偏好',async()=>{
                if(!confirm('移除这条旧偏好？\n'+other.text))return;
                await api('personal',{action:'memory.delete',id:other.id,category:'preferences'});await show(which);
              }));
            }card.append(details);}
          card.append(el('small',({preferences:'偏好',facts:'事实',episodes:'情节'}[row.category]||'偏好')+' · '+origin+(row.updated?' · '+new Date(row.updated).toLocaleString():'')),el('p',content),button('编辑',async()=>{
            const form=document.createElement('form'),field=document.createElement('textarea'),save=el('button','保存修改');
            field.required=true;field.maxLength=4000;field.value=content;save.className='plain';
            form.append(field,save);form.onsubmit=act(async()=>{await api('personal',{action:'memory.update',id:row.id,category:row.category,text:field.value});await show(which);});
            card.replaceChildren(form);field.focus();}),button('删除',async()=>{await api('personal',{action:'memory.delete',id:row.id,category:row.category});await show(which);}));
        } else if(which==='activity') {
          const v=row.data; card.append(el('strong',v.prompt||v.routine||'任务'),assistantReply(v),el('small',new Date(row.created).toLocaleString()));
          merchantLinks(card,v.merchants);
          if(v.drafts?.length) card.append(button('核对日程',()=>{addDrafts(v.drafts);navigate('calendar');}));
          if(v.sessionId)card.append(button('继续对话',()=>{document.dispatchEvent(new CustomEvent('workspace:resume',{detail:v.sessionId}));}));
          if(v.routine&&v.error&&v.sessionId)card.append(button('后台重试',()=>startRoutine(v.routineRunId?
            {op:'retry',id:v.routineRunId}:{op:'retry',activityId:row.id})));
        }
        panel.append(card);
      }
    } catch(error){if(n===revision)feedback.textContent=error.message;}
  }
  document.addEventListener('workspace:view',e=>{
    if(e.detail==='notifications')dismissToast();
    if(resourceViews.includes(e.detail))show(e.detail);
    else {selected=null;revision++;}
  });
  $('#goal-form').onsubmit=act(async e=>{
    await api('goals',{op:'add',title:$('#goal-title').value,steps:$('#goal-steps').value.split('\n')});
    e.target.reset();await show('goals');
  });
  $('#library-search').onsubmit=act(async()=>{queries[selected]=$('#library-query').value.trim();await show(selected);});
  $('#clear-library-search').onclick=act(async()=>{queries[selected]='';await show(selected);});
  $('#refresh-resources').onclick=act(()=>show(selected));
  $('#file-form').onsubmit=act(async e=>{
    await uploadDocument(api,$('#doc-file').files[0],p=>{if(selected==='files')feedback.textContent='正在保存文件 '+p+'%';});e.target.reset();queries.files='';if(selected==='files')await show('files');
  });
  $('#calendar-list').onclick=act(async()=>{
    const [remote,local]=await Promise.all([api('calendar',{op:'list'}),api('store',{op:'all',kind:'events'})]);
    $('#remote-calendar').replaceChildren(...remote.value.map(c=>new Option(c.name,c.id)));
    $('#publish-event').replaceChildren(...local.value.map(c=>new Option(c.date+' '+c.title,c.id)));
  });
  $('#calendar-import').onclick=act(async()=>{
    const result=await api('calendar',{op:'import',calendar:$('#remote-calendar').value,zone:Intl.DateTimeFormat().resolvedOptions().timeZone});
    addDrafts(result.value);feedback.textContent='已取得 '+result.value.length+' 项日程供核对。';
  });
  $('#calendar-publish').onclick=act(async()=>{
    await api('calendar',{op:'publish',calendar:$('#remote-calendar').value,id:$('#publish-event').value,zone:Intl.DateTimeFormat().resolvedOptions().timeZone});
    feedback.textContent='已写入所选 iCloud 日历。';
  });
  let microsoftReady=false,authSequence=0;
  function setMailMode(configured=microsoftReady){
    microsoftReady=Boolean(configured);
    const ms=$('#mail-provider').value==='microsoft';
    for(const id of ['mail-address','mail-password']){const input=$('#'+id);input.required=!ms;input.closest('label').hidden=ms;}
    $('#mail-form small').textContent=ms?(microsoftReady?'在微软登录页核对应用与邮件权限，返回这里完成连接。':'管理员需要先配置 Microsoft 应用客户端 ID。'):'请启用 IMAP/SMTP，并使用邮箱客户端授权码或应用专用密码。';
    $('#mail-form button').textContent=ms?'使用 Microsoft 登录':'连接邮箱';
    $('#mail-form button').disabled=ms&&!microsoftReady;
  }
  $('#mail-provider').onchange=()=>setMailMode();
  $('#mail-address').onchange=()=>{
    const inferred={'qq.com':'qq','foxmail.com':'foxmail','163.com':'163','126.com':'126','yeah.net':'yeah','gmail.com':'gmail','icloud.com':'icloud','yahoo.com':'yahoo','aol.com':'aol','hotmail.com':'microsoft','outlook.com':'microsoft','live.com':'microsoft'}[$('#mail-address').value.trim().toLowerCase().split('@')[1]];
    if(inferred){$('#mail-provider').value=inferred;setMailMode();}
  };
  $('#ms-app-form').onsubmit=act(async()=>{await api('mail',{op:'ms-configure',clientId:$('#ms-client-id').value.trim()});$('#ms-client-id').value='';await show('mail');});
  $('#mail-form').onsubmit=act(async e=>{
    if($('#mail-provider').value==='microsoft'){
      const run=++authSequence,box=$('#ms-flow'),start=(await api('mail',{op:'ms-start'})).value;
      const link=el('a','打开 Microsoft 登录页');link.href=start.url;link.target='_blank';link.rel='noopener noreferrer';
      box.hidden=false;box.replaceChildren(link,el('p','登录代码 '+start.userCode),button('取消授权',async()=>{authSequence++;await api('mail',{op:'ms-cancel'});box.hidden=true;}));
      let delay=start.interval;
      while(run===authSequence){
        await new Promise(resolve=>setTimeout(resolve,delay*1000));if(run!==authSequence)return;
        const r=(await api('mail',{op:'ms-poll'})).value;if(!r.pending)break;delay=r.interval;
      }
      box.hidden=true;
    }else await api('mail',{op:'connect',provider:$('#mail-provider').value,address:$('#mail-address').value,password:$('#mail-password').value});
    e.target.reset();if(selected==='mail')await show('mail');
  });
  $('#mail-disconnect').onclick=act(async()=>{if(window.confirm('断开邮箱并清除已同步的邮件快照？')){await api('mail',{op:'disconnect'});await show('mail');}});
  $('#mail-sync').onclick=act(async()=>{const r=await api('mail',{op:'sync'});await show('mail');if(selected==='mail')feedback.textContent='已同步 '+r.value.length+' 封邮件，可让助理整理。';});
  $('#memory-kind').onchange=()=>show('memory');
  $('#memory-form').onsubmit=act(async e=>{await api('personal',{action:'memory.save',text:$('#memory-text').value,category:$('#memory-save-kind').value});e.target.reset();queries.memory='';if(selected==='memory')await show('memory');});
  $('#routine-form').onsubmit=act(async e=>{await api('routines',{op:'add',prompt:$('#routine-prompt').value,
    due:new Date($('#routine-time').value).toISOString(),days:Number($('#routine-repeat').value)||0,onMail:$('#routine-repeat').value==='email',syncMail:$('#routine-mail').checked,notifyMail:$('#routine-notify').checked,zone:Intl.DateTimeFormat().resolvedOptions().timeZone});
    e.target.reset();await show('routines');});
  setInterval(()=>{if(!document.hidden&&selected==='routines')show('routines',true);},5500);
  setInterval(()=>{if(!document.hidden && (selected==='activity'||selected==='mail'&&panel.querySelector('[data-pending]')))show(selected);},30000);
  window.addEventListener('focus', async()=>{try {const s=await(await fetch('/api/me',{cache:'no-store'})).json();
    if(s.user?.id!==user.id)location.reload();} catch {}});
}
