const node=(tag,text='')=>{const n=document.createElement(tag);n.textContent=text;return n;};
const zone=()=>Intl.DateTimeFormat().resolvedOptions().timeZone;
function input(label,type,value=''){
  const field=node('label',label),control=node(type==='textarea'?'textarea':'input');
  if(type!=='textarea')control.type=type;
  if(type==='checkbox')control.checked=Boolean(value);else control.value=value;
  field.append(control);return [field,control];
}

export async function sourcePreview(api,ref){
  const data=await api('personal',{action:'projects.source',id:ref.projectId,version:ref.version,fileId:ref.fileId});
  const box=node('dialog');box.className='source-dialog';
  const close=node('button','关闭');close.className='plain';close.onclick=()=>box.close();
  box.append(node('h2',data.title),node('small','项目版本 '+ref.version+' · '+ref.label),node('pre',data.content||'没有可读取的文字。'),node('p',data.note),close);
  document.body.append(box);box.addEventListener('close',()=>box.remove(),{once:true});box.showModal();
}

export async function projectsView(panel,feedback,api,button,current,refresh){
  const call=(op,data={})=>api('personal',{action:'projects.'+op,...data});
  const [projects,library]=await Promise.all([call('list'),api('personal',{action:'files.list'})]);
  if(!current())return;
  feedback.textContent=projects.items.length?'':'把固定指令和多份资料带入同一项目的每次对话。';
  function editor(project){
    panel.replaceChildren();
    const form=node('section');form.className='workspace-editor';
    const [tl,title]=input('项目名称','text',project?.title),[il,instructions]=input('固定指令','textarea',project?.instructions);
    title.maxLength=160;instructions.maxLength=3000;instructions.rows=3;
    form.append(tl,il,node('h3','参考文件 · 最多八份'));
    const sources=new Map((project?.files||[]).map(f=>[f.id,f]));
    for(const f of library.files)sources.set(f.id,f);
    const choices=[];
    for(const f of sources.values()){
      const [label,check]=input(f.title,'checkbox',project?.files.some(i=>i.id===f.id));
      label.className='goal-step';form.append(label);choices.push([f.id,check]);
    }
    form.append(button('保存项目',async()=>{
      await call(project?'edit':'create',{id:project?.id,expected:project?.version,title:title.value,instructions:instructions.value,fileIds:choices.filter(x=>x[1].checked).map(x=>x[0])});
      if(current())await refresh();
    }),button('取消',refresh));panel.append(form);title.focus();
  }
  panel.append(button('新建项目',()=>editor(null)));
  for(const p of projects.items){
    const card=node('article');card.className='resource-card';
    card.append(node('strong',p.title),node('small','版本 '+p.version+' · '+p.files.length+' 份资料'),node('p',p.instructions));
    for(const [i,f] of p.files.entries())card.append(button('S'+(i+1)+' · '+f.title,()=>sourcePreview(api,{projectId:p.id,version:p.version,fileId:f.id,label:'S'+(i+1)})));
    card.append(button('新建项目会话',async()=>{
      const r=await api('conversations',{op:'create',projectId:p.id,projectTitle:p.title});
      document.dispatchEvent(new CustomEvent('workspace:resume',{detail:r.id}));
    }),button('项目会话',async e=>{
      const list=node('section');list.className='workspace-editor';card.append(list);
      let mark=null;
      async function page(){
        const r=await api('conversations',{op:'list',projectId:p.id,before:mark});
        if(!current()||!card.isConnected)return;
        list.querySelector('[data-next]')?.remove();
        for(const chat of r.items)list.append(button(chat.title,()=>document.dispatchEvent(new CustomEvent('workspace:resume',{detail:chat.id}))));
        if(!r.items.length)list.append(node('small','还没有项目会话。'));
        mark=r.next;if(mark){const next=button('更早的会话',page);next.dataset.next='1';list.append(next);}
      }
      e.currentTarget.hidden=true;await page();
    }),button('编辑项目',()=>editor(p)));
    if(p.version>1)card.append(button('版本历史',async()=>{
      const data=await call('get',{id:p.id});if(!current()||!card.isConnected)return;
      const history=node('div');history.className='workspace-editor';
      for(const version of data.versions.slice().reverse()){
        const b=button('查看版本 '+version,async()=>{
          const {project}=await call('get',{id:p.id,version});const detail=node('div');
          detail.append(node('p',project.instructions),node('p',project.files.map(f=>f.title).join('、')));
          if(version!==p.version)detail.append(button('恢复为新版本',async()=>{await call('restore',{id:p.id,version,expected:p.version});await refresh();}));
          b.replaceWith(detail);
        });history.append(b);
      }card.append(history);
    }));panel.append(card);
  }
}

export async function briefsView(panel,feedback,api,button,current,refresh){
  const call=(op,data={})=>api('briefs',{op,zone:zone(),...data});
  const data=await call('list');if(!current())return;
  const p=data.settings,form=node('section');form.className='workspace-editor';
  const [el,enabled]=input('每天生成晨报','checkbox',p.enabled),[al,at]=input('生成时间','time',p.at),
    [ql,quietFrom]=input('免打扰开始','time',p.quietFrom),[rl,quietTo]=input('免打扰结束','time',p.quietTo);
  form.append(el,al,ql,rl,button('保存晨报设置',async()=>{await call('settings',{enabled:enabled.checked,at:at.value,quietFrom:quietFrom.value,quietTo:quietTo.value});await refresh();}),
    button('现在生成',async()=>{await call('generate');await refresh();}));
  if(p.enabled)form.append(button('推迟一小时',async()=>{await call('snooze',{minutes:60});await refresh();}),button('推迟一天',async()=>{await call('snooze',{minutes:1440});await refresh();}));
  feedback.textContent=data.next?'下次晨报 '+new Date(data.next).toLocaleString():'可立即生成，或设定每天的送达时间。';panel.append(form);
  for(const r of data.reports){
    const card=node('article');card.className='resource-card';card.append(node('h3',r.date+' 晨报'));
    const section=(title,items,empty)=>{card.append(node('strong',title));if(!items.length)card.append(node('p',empty));for(const item of items)card.append(node('p',item));};
    section('今日日程',r.agenda.map(x=>(x.time||'全天')+' · '+x.title+(x.mail.length?' · 相关邮件 '+x.mail.join('、'):'')),'没有已确认的日程。');
    section('目标的下一步',r.goals.map(g=>g.title+(g.next?' · '+g.next:'')),'没有进行中的目标。');
    section('最近同步的邮件',r.mail.map(m=>m.subject+' · '+m.from),r.hasSnapshot?'收件箱快照为空。':'尚未同步邮箱。');
    panel.append(card);
  }
}
