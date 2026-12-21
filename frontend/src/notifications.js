import {assistantReply} from './documents.js';

const statusNames={queued:'等待执行',running:'执行中',done:'已完成',failed:'失败'};
const stages={starting:'正在启动助理',memory:'正在检索记忆',analysis:'正在分析',tool:'正在调用工具',
  review:'正在整理工具结果',answering:'正在生成报告',saving:'正在保存结果',delegating:'子 Agent 正在处理'};

function el(tag,text='',className=''){
  const node=document.createElement(tag);
  node.textContent=text;
  if(className)node.className=className;
  return node;
}

function routineStatus(job){
  const progress=job.progress||job.result?.progress||{};
  if(job.reconnecting)return '连接中断，正在重连…';
  const parts=[(job.status==='running'&&stages[progress.stage])||statusNames[job.status]||'正在执行'];
  for(const a of progress.agents||[]){
    if(a.status==='running')parts.push(a.name+(a.tool?' · '+a.tool:''));
  }
  if(progress.step)parts.push('第 '+progress.step+' 步');
  if(progress.stage==='tool'&&progress.tool)parts.push(progress.toolLabel||progress.tool);
  return parts.join(' · ');
}

export async function showRoutine(id,api,watchJob){
  const job=await api('job',{id});
  const dialog=el('dialog','','source-dialog routine-dialog');
  const head=el('div','','section-title'),close=el('button','关闭','plain');
  close.type='button';
  const heading=el('h2','后台任务结果'),content=el('div'),status=el('p','','routine-status');
  const controller=new AbortController();
  heading.id='routine-dialog-title';
  dialog.setAttribute('aria-labelledby',heading.id);
  status.setAttribute('role','status');
  close.onclick=()=>dialog.close();
  head.append(heading,close);
  dialog.append(head,status,content);
  dialog.addEventListener('close',()=>{controller.abort();dialog.remove();},{once:true});
  document.body.append(dialog);dialog.showModal();

  function final(result){
    status.textContent=result.error?'执行失败':'已完成';
    content.replaceChildren(assistantReply(result));
    if(result.sessionId){
      const open=el('button','继续对话','plain');open.type='button';
      open.onclick=()=>{dialog.close();document.dispatchEvent(new CustomEvent('workspace:resume',{detail:result.sessionId}));};
      content.append(open);
    }
  }

  if(job.status==='done'||job.status==='failed')final(job.result||{error:'未收到任务结果。'});
  else{
    status.textContent=routineStatus(job);
    watchJob(id,next=>{status.textContent=routineStatus(next);},controller.signal)
      .then(result=>{if(result&&!controller.signal.aborted)final(result);})
      .catch(error=>{if(!controller.signal.aborted)final({error:error.message});});
  }
}

export function routineView(panel,feedback,result,button,api,open,submit,refresh){
  const fragment=document.createDocumentFragment();
  fragment.append(el('h3','已安排计划'));
  if(!result.items.length)fragment.append(el('p','暂无计划。','routine-status'));
  for(const row of result.items){
    const card=el('article','','resource-card');
    const frequency=row.on_mail?'收到新邮件时':{0:'单次',1:'每天',7:'每周'}[row.repeat_days];
    const actions=el('div','','toolbar');
    actions.append(button('立即运行',()=>submit({op:'run',id:row.id})),button('移除计划',async()=>{
      await api('routines',{op:'remove',id:row.id});await refresh();
    }));
    card.append(el('strong',row.prompt),el('p',new Date(row.due).toLocaleString()+' · '+frequency),actions);
    fragment.append(card);
  }
  fragment.append(el('h3','最近执行'));
  if(!result.runs.length)fragment.append(el('p','暂无执行记录。','routine-status'));
  for(const row of result.runs){
    const card=el('article','','resource-card'),actions=el('div','','toolbar');
    actions.append(button(row.status==='done'||row.status==='failed'?'查看结果':'查看进度',()=>open(row.id)));
    if(row.status==='failed')actions.append(button('重试',()=>submit({op:'retry',id:row.id})));
    card.append(el('strong',row.prompt),el('p',routineStatus(row)+' · '+new Date(row.started||row.created).toLocaleString(),'routine-status'),actions);
    fragment.append(card);
  }
  panel.replaceChildren(fragment);
  feedback.textContent='';
}

export async function noticesView(panel,feedback,api,open,update,button,valid,refresh){
  const result=await api('notifications',{op:'list'});
  if(!valid())return;
  update(result);
  const list=el('div','','notice-list');
  const head=el('div','','section-title');
  const count=el('p',result.unread?result.unread+' 条未读':'全部已读','routine-status');
  const readAll=button('全部标为已读',async()=>{
    update(await api('notifications',{op:'read-all',through:result.latest}));
    await refresh();
  });
  readAll.disabled=!result.unread;
  head.append(count,readAll);
  function append(items){
    for(const row of items){
      const content=row.data, card=el('article','','resource-card notice-item'+(row.read_at?'':' notice-unread'));
      const label=el('div','','section-title');
      label.append(el('strong',content.title),el('small',row.read_at?'已读':'未读','notice-state'));
      const actions=el('div','','toolbar');
      const read=async()=>{
        if(row.read_at)return;
        update(await api('notifications',{op:'read',id:row.id}));
        await refresh();
      };
      if(content.runId)actions.append(button('查看结果',async()=>{await read();await open(content.runId);}));
      if(!row.read_at)actions.append(button('标为已读',read));
      card.append(label,el('p',content.message),el('small',new Date(row.created).toLocaleString()),actions);
      list.append(card);
    }
  }
  append(result.items);
  let before=result.next;
  const older=button('更早的通知',async()=>{
    const page=await api('notifications',{op:'list',before});
    if(!valid())return;
    append(page.items);before=page.next;older.hidden=!before;
  });
  older.hidden=!before;
  panel.replaceChildren(head,list,older);
  feedback.textContent=result.items.length?'':'暂无个人通知。';
}
