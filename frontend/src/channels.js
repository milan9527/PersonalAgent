import {mcpExample, parseMcpImport} from './mcp-import.js';

const platforms = {
  wechat:{name:'微信服务号',icon:'wechat',description:'在服务号会话中提问，通过客服消息接收回复。',steps:'在微信开发者平台配置服务器 URL，选择 XML 和安全模式。服务号需具备客服消息权限，并按平台要求配置出口 IP 白名单。',docs:'https://developers.weixin.qq.com/doc/service/guide/dev/push/',fields:{appId:'AppID',appSecret:'AppSecret',token:'Token',aesKey:'EncodingAESKey'}},
  wecom:{name:'企业微信',icon:'people-fill',description:'通过企业自建应用与助理私聊。',steps:'在自建应用的「接收消息」中设置 URL、Token 和 EncodingAESKey，配置应用可见范围及可信 IP。',docs:'https://developer.work.weixin.qq.com/document/path/90930',fields:{corpId:'企业 ID（CorpID）',agentId:'应用 AgentId',appSecret:'应用 Secret',token:'Token',aesKey:'EncodingAESKey'}},
  feishu:{name:'飞书',icon:'send-fill',description:'在飞书机器人单聊中收发助理消息。',steps:'启用自建应用的机器人能力，选择将事件发送到开发者服务器，配置 Encrypt Key 并订阅 im.message.receive_v1。开通单聊消息读取及机器人发消息权限，发布应用。',docs:'https://open.feishu.cn/document/server-docs/im-v1/message/events/receive',fields:{appId:'App ID',appSecret:'App Secret',verificationToken:'Verification Token',encryptKey:'Encrypt Key'}}
};
function el(tag,text,cls){const e=document.createElement(tag);if(text)e.textContent=text;if(cls)e.className=cls;return e;}
function action(label,run,info){
  const b=el('button',label,'plain');b.type='button';
  b.onclick=async()=>{b.disabled=true;try{await run();}catch(e){info.textContent=e.message;}finally{b.disabled=false;}};
  return b;
}
async function renderMcp(container,api){
  const info=el('p','正在加载 MCP 连接…','channel-feedback');
  info.setAttribute('role','status');
  const add=el('details'),form=el('form',null,'channel-form'),list=el('div',null,'mcp-connections');
  add.append(el('summary','添加 MCP 服务'),form);
  for(const field of [
    {name:'name',label:'连接名称',type:'text',maxLength:60,required:true},
    {name:'url',label:'MCP 服务地址（HTTPS）',type:'url',maxLength:2048,required:true,placeholder:'https://example.com/mcp'},
    {name:'token',label:'Bearer Token（可选）',type:'password',maxLength:8192,autocomplete:'off'}
  ]){
    const {label,...options}=field,input=Object.assign(el('input'),options),row=el('label',label);
    row.append(input);form.append(row);
  }
  const submit=el('button','连接并读取工具','primary');form.append(submit);
  const importer=el('details'),importForm=el('form',null,'channel-form'),importLabel=el('label','MCP 配置（JSON）');
  const input=Object.assign(el('textarea'),{rows:9,required:true,maxLength:128000,placeholder:mcpExample,
    spellcheck:false,autocomplete:'off'});
  const importButton=el('button','导入并读取工具','primary');
  const report=el('p',null,'channel-feedback'),issues=el('ul',null,'mcp-import-issues');
  report.setAttribute('role','status');issues.hidden=true;
  importLabel.append(input);importForm.append(importLabel,importButton);
  importer.append(el('summary','导入 MCP JSON'),
    el('p','粘贴包含 mcpServers 或 servers 的配置。支持公开 HTTPS Streamable HTTP 地址和可选 Bearer Token。'),
    importForm,report,issues);
  container.append(el('h2','自定义 MCP'),el('p','连接 Streamable HTTP 服务，选中工具并保存后，助理可在对话中调用。'),info,add,importer,list);
  let id=crypto.randomUUID(),saved=[],busy=false;
  function setBusy(value){
    busy=value;submit.disabled=value;importButton.disabled=value;input.readOnly=value;
  }
  function render(result){
    saved=result.items;
    list.replaceChildren();
    for(const row of result.items){
      const card=el('section',null,'mcp-connection'),head=el('div',null,'channel-head');
      head.append(el('strong',row.name),el('span',row.enabled?'已启用':'已暂停','channel-state'+(row.enabled?' connected':'')));
      card.append(head,el('p',row.url,'mcp-url'));
      const detail=el('details'),enabled=el('input'),label=el('label',null,'mcp-check');
      enabled.type='checkbox';enabled.checked=row.enabled;label.append(enabled,el('span','启用此连接'));
      const count=row.tools.filter(tool=>tool.enabled).length;
      detail.append(el('summary',`已授权 ${count} / ${row.tools.length} 个工具`),label);
      const options=[];
      for(const tool of row.tools){
        const check=el('input'),choice=el('label',null,'mcp-check'),title=el('span',tool.name);
        check.type='checkbox';check.checked=tool.enabled;
        if(tool.description)title.append(el('small',tool.description));
        choice.append(check,title);detail.append(choice);options.push([check,tool.name]);
      }
      const update=async(op,extra={})=>{
        if(busy)throw new Error('MCP 连接正在更新，请稍候。');
        setBusy(true);
        try{return await api('mcp',{action:'mcp.'+op,id:row.id,revision:row.revision,...extra});}
        finally{setBusy(false);}
      };
      const buttons=el('div',null,'toolbar');
      buttons.append(action('保存权限',async()=>{
        render(await update('configure',{enabled:enabled.checked,tools:options.filter(([check])=>check.checked).map(([,name])=>name)}));
        info.textContent='已保存，下一轮对话生效。';
      },info),action('刷新工具',async()=>{
        render(await update('refresh'));info.textContent='工具列表已刷新，新工具或说明有变更的工具需重新授权。';
      },info),action('移除连接',async()=>{
        if(confirm(`移除「${row.name}」及其工具授权？`)){render(await update('remove'));info.textContent='连接已移除。';}
      },info));
      detail.append(buttons);card.append(detail);list.append(card);
    }
  }
  form.onsubmit=async event=>{
    event.preventDefault();if(busy)return;
    setBusy(true);info.textContent='正在连接并读取工具…';
    try{
      render(await api('mcp',{action:'mcp.add',id,...Object.fromEntries(new FormData(form))}));
      form.reset();add.open=false;id=crypto.randomUUID();
      info.textContent='连接成功。展开连接，选择要授权的工具。';
      list.firstElementChild?.querySelector('summary')?.focus();
    }catch(error){info.textContent=error.message;}
    finally{setBusy(false);}
  };
  importForm.onsubmit=async event=>{
    event.preventDefault();if(busy)return;
    issues.replaceChildren();issues.hidden=true;
    let batch;
    try{batch=parseMcpImport(input.value);}
    catch(error){report.textContent=error.message;return;}
    setBusy(true);
    let imported=0,skipped=0;
    const failed=[];
    try{
      for(const entry of batch.connections){
        report.textContent=`正在处理 ${imported+skipped+failed.length+1} / ${batch.connections.length} 个连接…`;
        try{
          if(entry.error)throw new Error(entry.error);
          const {name,url}=entry.config;
          const existing=saved.find(row=>row.name.toLowerCase()===name.toLowerCase());
          if(existing){
            if(new URL(existing.url).href!==new URL(url).href)throw new Error('同名连接使用了其他地址，请改名后导入。');
            skipped++;
            continue;
          }
          render(await api('mcp',{action:'mcp.add',id:crypto.randomUUID(),...entry.config}));
          imported++;
        }catch(error){
          failed.push([entry.key,entry.spec]);
          issues.append(el('li',(entry.name||'未命名连接')+' · '+error.message));
        }
      }
      issues.hidden=!failed.length;
      report.textContent=[
        imported&&`已导入 ${imported} 个连接，请在下方授权工具`,
        skipped&&`${skipped} 个已存在并保留原配置`,
        failed.length&&`${failed.length} 个未导入`
      ].filter(Boolean).join('。')+'。';
      input.value=failed.length?JSON.stringify({[batch.format]:Object.fromEntries(failed)},null,2):'';
    }finally{setBusy(false);}
  };
  setBusy(true);
  try{
    const result=await api('mcp',{action:'mcp.list'});
    render(result);info.textContent=result.items.length?'':'尚未连接 MCP 服务。';
  }catch(error){info.textContent=error.message;}
  finally{setBusy(false);}
}
export async function renderChannels(container,api,admin){
  const mcp=el('article',null,'channel-card mcp-card');
  const mcpReady=renderMcp(mcp,api);
  const cards=await Promise.all(Object.entries(platforms).map(async([channel,p])=>{
    const card=el('article',null,'channel-card');const status=el('span','正在读取','channel-state');
    const head=el('div',null,'channel-head'),tile=el('span',null,'tile '+channel);
    const glyph=el('i',null,'bi bi-'+p.icon);glyph.setAttribute('aria-hidden','true');tile.append(glyph);
    head.append(tile,el('strong',p.name),status);card.append(head,el('p',p.description));
    const info=el('p',null,'channel-feedback');info.setAttribute('role','status');card.append(info);
    let state;
    try{state=await api('channels',{channel});}catch(e){status.textContent='暂不可用';info.textContent=e.message;return card;}
    status.textContent=state.connected?'已绑定':state.configured?'可绑定':'待配置';
    status.classList.toggle('connected',state.connected);
    const refresh=()=>renderChannels(container,api,admin);
    if(state.connected)card.append(action('解除绑定',async()=>{if(confirm('解除与'+p.name+'的绑定？')){await api('channels',{channel,op:'disconnect'});await refresh();}},info));
    else if(state.configured)card.append(action('生成连接码',async()=>{
      const result=await api('channels',{channel,op:'link'});
      info.textContent='在'+p.name+'私聊中发送「连接 '+result.code+'」，10 分钟内有效。发送后点击上方刷新。';
    },info));
    else if(!admin)info.textContent='请联系管理员完成平台配置。';
    if(admin){
      const details=el('details'),form=el('form',null,'channel-form');details.append(el('summary','配置'+p.name),el('p',p.steps));
      const url=location.origin+'/api/'+channel+'/webhook',cb=el('label','回调地址'),input=el('input');
      input.readOnly=true;input.value=url;cb.append(input);details.append(cb,action('复制回调地址',async()=>{await navigator.clipboard.writeText(url);info.textContent='已复制回调地址。';},info));
      for(const [field,title] of Object.entries(p.fields)){
        const label=el('label',title),input=el('input');
        input.name=field;input.type=['appId','corpId','agentId'].includes(field)?'text':'password';input.autocomplete='off';input.required=true;input.maxLength=512;
        label.append(input);form.append(label);
      }
      const save=el('button','保存平台配置','primary');form.append(save);
      form.onsubmit=async e=>{e.preventDefault();save.disabled=true;try{
        await api('channels',{channel,op:'configure',config:Object.fromEntries(new FormData(form))});
        form.reset();await refresh();
      }catch(err){info.textContent=err.message;}finally{save.disabled=false;}};
      const doc=el('a','打开平台文档');doc.href=p.docs;doc.target='_blank';doc.rel='noopener noreferrer';details.append(form,doc);card.append(details);
    }
    return card;
  }));
  container.replaceChildren(...cards,mcp);
  await mcpReady;
}
