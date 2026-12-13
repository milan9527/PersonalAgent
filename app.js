import { initShell, navigate } from './shell.js';
import {saveBlob} from './android-client.js';
import {initChat} from './chat.js';
import { accounts, cloudStore, api } from './account.js';
import { openDB } from 'idb';
import { conflicts, eventKey, extract, toCalendar, validate } from './calendar.js';

const $ = selector => document.querySelector(selector);
let cloudUser=null;
const offlineDB = () => openDB('notice-calendar', 1, {
  upgrade(db) {
    const events = db.createObjectStore('events', { keyPath: 'id' });
    events.createIndex('identity', 'identity', { unique: true });
    db.createObjectStore('preferences');
  }
});
let database;
const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('notice-calendar') : null;
const saved = $('#saved');
const drafts = $('#drafts');
const messages = $('#message');
let agenda = [];

function node(tag, text, className) {
  const element = document.createElement(tag);
  element.textContent = text;
  if (className) element.className = className;
  return element;
}

function formatTime(event) {
  const endDate = event.endDate ? event.endDate + ' ' : '';
  if (event.time) return event.date + ' ' + event.time + ' – ' + endDate + event.endTime;
  return [event.date, event.endDate].filter(Boolean).join(' – ') + ' · 全天';
}

function readDraft(form) {
  const data = Object.fromEntries(new FormData(form));
  data.title = data.title.trim();
  return data;
}

function review(form) {
  const data = readDraft(form);
  let message = validate(data);
  if (!message) {
    const collisions = conflicts(data, agenda);
    if (agenda.some(event => event.identity === eventKey(data))) message = '这项日程已确认，请检查是否重复。';
    else if (collisions.length) message = '时间与「' + collisions.map(c => c.title).join('」「') + '」重叠，可调整时间或保留两项。';
  }
  form.querySelector('.warning').textContent = message;
}

async function refreshAgenda() {
  const db = await database;
  agenda = (await db.getAll('events')).sort((a, b) =>
    (a.date + a.time).localeCompare(b.date + b.time) || a.title.localeCompare(b.title, 'zh'));
  renderAgenda();
}

const localDate=d=>[d.getFullYear(),String(d.getMonth()+1).padStart(2,'0'),String(d.getDate()).padStart(2,'0')].join('-');
const today=()=>localDate(new Date());
let cursor = new Date(), selectedDay=today();
function renderAgenda(){
  const start=new Date(cursor);start.setDate(start.getDate()-(start.getDay()+6)%7);
  const strip=$('#week-strip');strip.replaceChildren();
  $('#week-label').textContent=start.toLocaleDateString('zh-CN',{year:'numeric',month:'long'});
  for(let i=0;i<7;i++){
    const d=new Date(start);d.setDate(start.getDate()+i);const key=localDate(d);
    const b=node('button','','day');b.type='button';b.setAttribute('aria-label',key);
    b.setAttribute('aria-pressed',String(key===selectedDay));if(key===today())b.setAttribute('aria-current','date');
    b.append(node('small','一二三四五六日'[i]),node('span',String(d.getDate())));
    if(agenda.some(e=>e.date<=key&&(e.endDate||e.date)>=key))b.classList.add('has-event');
    b.onclick=()=>{selectedDay=key;renderAgenda();};strip.append(b);
  }
  const count=agenda.filter(e=>e.date<=today()&&(e.endDate||e.date)>=today()).length;
  $('#agenda-summary').textContent=count?'今天有 '+count+' 项已确认日程':'今天暂时没有已确认的日程';
  $('#day-label').textContent=selectedDay?(selectedDay===today()?'今日安排':selectedDay):'全部已确认日程';
  const visible=selectedDay?agenda.filter(e=>e.date<=selectedDay&&(e.endDate||e.date)>=selectedDay):agenda;
  saved.replaceChildren();
  if(!visible.length){
    const empty=node('div','','empty');const glyph=node('i','','bi bi-calendar2-check');glyph.setAttribute('aria-hidden','true');
    empty.append(glyph,node('span',selectedDay?'这一天还没有日程':'还没有已确认的日程'));saved.append(empty);
  }
  for (const event of visible) {
    const item = node('article', '', 'saved-item');
    const info = node('div', '');
    info.append(node('strong', event.title), node('p', formatTime(event)),
      node('small', event.reminder === null ? '无提醒' : '提前 ' + event.reminder + ' 分钟提醒'));
    const remove = node('button', '移除', 'link muted');
    remove.setAttribute('aria-label', '移除「' + event.title + '」');
    remove.onclick = guarded(async () => {
      await (await database).delete('events', event.id);
      channel?.postMessage('refresh');
      await refreshAgenda();
      messages.textContent = '已从本地列表移除「' + event.title + '」。';
    });
    item.append(info, remove);
    saved.append(item);
  }
  $('#download').disabled = !agenda.length;
  for (const form of drafts.children) review(form);
}

function shiftWeek(days){
  cursor.setDate(cursor.getDate()+days);selectedDay=localDate(cursor);renderAgenda();
}
$('#prev-week').onclick=()=>shiftWeek(-7);
$('#next-week').onclick=()=>shiftWeek(7);
$('#all-events').onclick=()=>{selectedDay=null;renderAgenda();};
document.addEventListener('workspace:view',e=>{
  if(e.detail==='home'||e.detail==='calendar'){cursor=new Date();selectedDay=e.detail==='home'?today():null;renderAgenda();}
});

function guarded(action) {
  return async (...args) => {
    try {
      await action(...args);
    } catch (error) {
      messages.textContent = error.name === 'ConstraintError' ? '这项日程已确认。' :
        '操作未完成，请检查浏览器是否允许本站保存数据，再重试。';
      console.error(error);
    }
  };
}

function closeDraft(form) {
  form.remove();
  $('#review').hidden = drafts.childElementCount === 0;
}

function addDraft(proposal) {
  $('#review').hidden = false;
  const form = $('#draft-template').content.firstElementChild.cloneNode(true);
  for (const input of form.querySelectorAll('input')) input.value = proposal[input.name] || '';
  const quote = form.querySelector('blockquote');
  if (proposal.source) {
    quote.textContent = proposal.source;
    quote.hidden = false;
  }
  form.querySelector('.hint').textContent = proposal.hint || '时间留空表示全天，日期和时间均按当地日历填写。';
  form.oninput = () => review(form);
  form.querySelector('.discard').onclick = () => closeDraft(form);
  form.onsubmit = guarded(async e => {
    e.preventDefault();
    const data = readDraft(form);
    if (validate(data)) { review(form); return; }
    const reminder = $('#reminder').value;
    const event = { ...data, id: crypto.randomUUID(), identity: eventKey(data),
      created: new Date().toISOString(), reminder: reminder === '' ? null : Number(reminder) };
    await (await database).add('events', event);
    closeDraft(form);
    channel?.postMessage('refresh');
    selectedDay=null;await refreshAgenda();
    messages.textContent = '已加入「' + event.title + '」。导出 .ics 后即可导入日历。';
  });
  drafts.append(form);
  review(form);
  return form;
}

$('#example').onclick = () => {
  $('#notice').value = '明天下午三点到四点，和设计组评审新版首页。\n后天 10:00–11:30 到学校礼堂参加家长会。';
  $('#notice').focus();
};

function addProposals(proposals) {
  const draftKey = data => JSON.stringify([data.title, data.date, data.endDate, data.time, data.endTime]);
  const pending = new Set(Array.from(drafts.children, form => draftKey(readDraft(form))));
  let added = 0;
  for (const proposal of proposals) {
    const key = draftKey(proposal);
    if (pending.has(key)) continue;
    pending.add(key);
    addDraft(proposal);
    added++;
  }
  return added;
}

$('#composer').onsubmit = e => {
  e.preventDefault();
  const proposals = extract($('#notice').value);
  const added = addProposals(proposals);
  messages.textContent = !proposals.length ? '没有识别到时间。可以补充日期，或选择手动添加。' :
    added ? '提取到 ' + added + ' 项新草稿，请对照原文核对。' : '相同的草稿已在下方待核对。';
};

$('#manual').onclick = () => addDraft({}).elements.title.focus();
$('#quick-add-event').onclick=()=>{navigate('calendar');const form=addDraft({date:today()});requestAnimationFrame(()=>form.elements.title.focus());};
$('#reminder').onchange = guarded(async e => {
  await (await database).put('preferences', e.target.value, 'reminder');
  channel?.postMessage('refresh');
});
$('#download').onclick = async () => {
  if (!agenda.length) return;
  const blob = new Blob([toCalendar(agenda)], { type: 'text/calendar;charset=utf-8' });
  try { await saveBlob(blob,'已确认日程.ics'); }
  catch(error) { messages.textContent=error.message;return; }
  messages.textContent = '已导出 ' + agenda.length + ' 项日程。用日历应用打开 .ics 文件即可导入。';
};

const load = guarded(async () => {
  if(!database)return;
  const reminder = await (await database).get('preferences', 'reminder');
  if (reminder !== undefined) $('#reminder').value = reminder;
  await refreshAgenda();
});
if (channel) channel.onmessage = load;
window.addEventListener('focus', load);

async function enableAssistant() {
  if (!['http:', 'https:'].includes(location.protocol)) {database=offlineDB();initShell(null);load();return;}
  const localDev=['localhost','127.0.0.1','[::1]'].includes(location.hostname);
  if(!localDev)$('main').hidden=true;
  const response = await fetch('/api/status', { cache: 'no-store' });
  if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) {if(localDev){database=offlineDB();initShell(null);load();return;}throw new Error('云端服务尚未就绪');}
  const status = await response.json();
  if (status.harness !== 'deepseek') return;
  if(status.auth==='account'){
    cloudUser=status.user;
    accounts(cloudUser,addProposals);
    if(!cloudUser)return;
    $('main').hidden=false;
    database=Promise.resolve(cloudStore());
    $('#access-token').required=false;$('#access-token').parentElement.hidden=true;
  } else database=offlineDB();
  initShell(cloudUser,true);load();
  $('#assistant').hidden = false;
  const output = $('#chat-output');
  if (!status.configured) {
    $('#chat-form').hidden = $('#new-chat').hidden = true;
    output.textContent = 'AI 助理等待服务端配置模型凭证。下方可使用本地日程提取。';
    return;
  }
  await initChat({user:cloudUser,api,addProposals,navigate,agenda:()=>database.then(db=>db.getAll('events'))});

}
enableAssistant().catch(() => {document.body.classList.remove('booting');$('main').hidden=false;$('#account-status').hidden=false;$('#account-status').textContent='服务连接失败，请刷新重试。';}); // Static and offline builds retain local extraction.
