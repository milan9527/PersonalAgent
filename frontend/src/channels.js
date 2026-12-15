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
export async function renderChannels(container,api,admin){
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
  container.replaceChildren(...cards);
}
