const labels = {home:'工作台',chat:'助理对话',calendar:'日程管理',activity:'活动记录',goals:'目标与计划',projects:'项目空间',briefs:'每日晨报',files:'我的文件',
  agents:'我的 Agent',memory:'个人记忆',routines:'后台任务',notifications:'个人通知',channels:'应用连接',capabilities:'工具与技能',mail:'邮箱与审批',admin:'账号管理'};
export const resourceViews = Object.keys(labels).filter(k=>!['home','chat','calendar'].includes(k));
let ready=false, online=false, hasAssistant=false, admin=false;
const $=s=>document.querySelector(s);
function closeMenu(restore=false){
  const open=document.body.classList.contains('nav-open');
  document.body.classList.remove('nav-open');$('#nav-shade').hidden=true;$('#open-menu').setAttribute('aria-expanded','false');
  if(restore&&open)$('#open-menu').focus();
}
function route(){
  if(!ready)return;
  const wanted=location.hash.slice(1);
  const view=Object.hasOwn(labels,wanted)&&(wanted!=='admin'||admin)&&(!resourceViews.includes(wanted)||online)&&(wanted!=='chat'||hasAssistant)?wanted:online?'home':'calendar';
  document.body.dataset.view=view;document.title=labels[view]+' · 个人助理';
  $('#page-title').textContent=$('#breadcrumb').textContent=labels[view];
  for(const el of document.querySelectorAll('#main-navigation [data-to], #notifications-open')){
    if(el.dataset.to===view)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');
  }
  closeMenu();document.dispatchEvent(new CustomEvent('workspace:view',{detail:view}));window.scrollTo({top:0});
}
export function navigate(view){
  if(location.hash==='#'+view)route();else location.hash=view;
}
export function initShell(user,assistant=false){
  ready=true;online=Boolean(user);hasAssistant=assistant;admin=Boolean(user?.admin);
  document.body.classList.remove('booting');document.body.classList.toggle('offline',!online);
  const now=new Date();
  $('#hero-date').textContent=new Intl.DateTimeFormat('zh-CN',{year:'numeric',month:'long',day:'numeric',weekday:'long'}).format(now);
  $('#find-open kbd').textContent=/Mac|iPhone|iPad/.test(navigator.platform)?'⌘ K':'Ctrl K';
  const hour=now.getHours();$('#greeting').textContent=(hour<6?'夜深了':hour<11?'早上好':hour<14?'中午好':hour<18?'下午好':'晚上好')+(user?'，'+user.username:'');
  if(assistant&&!online)document.body.classList.add('local-assistant');
  if(user)$('#avatar').textContent=Array.from(user.username)[0].toUpperCase();
  route();
}
document.addEventListener('click',e=>{const el=e.target.closest('[data-to]');if(el){navigate(el.dataset.to);}});
window.addEventListener('hashchange',route);
$('#open-menu').onclick=()=>{document.body.classList.add('nav-open');$('#nav-shade').hidden=false;$('#open-menu').setAttribute('aria-expanded','true');$('#close-menu').focus();};
$('#close-menu').onclick=$('#nav-shade').onclick=()=>closeMenu(true);
document.addEventListener('keydown',e=>{
  if(!document.body.classList.contains('nav-open'))return;
  if(e.key==='Escape')closeMenu(true);
  if(e.key==='Tab'){
    const focusable=[...$('#sidebar').querySelectorAll('button,a[href]')].filter(b=>b.getClientRects().length);
    if(e.shiftKey&&document.activeElement===focusable[0]){e.preventDefault();focusable.at(-1).focus();}
    if(!e.shiftKey&&document.activeElement===focusable.at(-1)){e.preventDefault();focusable[0].focus();}
  }
});

const finder=$('#finder'),query=$('#find-input'),results=$('#find-results');
function find(){
  const term=query.value.trim().toLocaleLowerCase();
  const pages=Object.entries(labels).filter(([id])=>(id!=='admin'||admin)&&(online||!resourceViews.includes(id))&&(hasAssistant||id!=='chat'));
  const items=pages.map(([id,label])=>({id,label,description:'工作区'}));
  if(online&&term){
    for(const name of ['微信服务号','企业微信','飞书'])items.push({id:'channels',label:name,description:'消息渠道'});
    for(const name of ['QQ 邮箱','网易 163 邮箱','网易 126 邮箱','网易 Yeah 邮箱','腾讯企业邮箱','Hotmail','Outlook.com','Foxmail','Yahoo Mail','AOL Mail','Gmail','iCloud Mail'])items.push({id:'mail',label:name,description:'邮箱与审批'});
    for(const item of [...__CAPABILITIES__.tools,...__CAPABILITIES__.skills])items.push({id:'capabilities',label:item.name,description:'管理扩展 · '+item.description});
  }
  results.replaceChildren();
  for(const item of items.filter(x=>(x.label+' '+x.description).toLocaleLowerCase().includes(term)).slice(0,16)){
    const btn=document.createElement('button'),name=document.createElement('strong'),desc=document.createElement('small');
    btn.type='button';name.textContent=item.label;desc.textContent=item.description;btn.append(name,desc);results.append(btn);
    btn.onclick=()=>{finder.close();document.dispatchEvent(new CustomEvent('workspace:find',{detail:item}));navigate(item.id);};
  }
  if(!results.childElementCount)results.textContent='没有匹配结果。';
}
function openFinder(){if(!ready||finder.open)return;query.value='';find();finder.showModal();query.focus();}
$('#find-open').onclick=openFinder;query.oninput=find;
document.addEventListener('keydown',e=>{if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'&&ready){e.preventDefault();openFinder();}});
finder.addEventListener('keydown',e=>{
  if(e.key==='Enter'&&document.activeElement===query&&results.firstElementChild){e.preventDefault();results.firstElementChild.click();return;}
  if(!['ArrowDown','ArrowUp'].includes(e.key)||!results.childElementCount)return;
  const buttons=[...results.children],i=buttons.indexOf(document.activeElement);
  e.preventDefault();buttons[(i+(e.key==='ArrowDown'?1:-1)+buttons.length)%buttons.length].focus();
});
