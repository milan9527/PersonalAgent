function element(tag,text,className) {
  const node=document.createElement(tag);
  if(text!==undefined)node.textContent=text;
  if(className)node.className=className;
  return node;
}

export async function renderCapabilities(panel,feedback,api,isCurrent,initialName) {
  const request=(action,data={})=>api('personal',{action:'extensions.'+action,...data});
  let {items}=await request('list');
  if(!isCurrent())return;
  const located=items.find(i=>i.name===initialName);
  function category(item){
    if(item.builtin)return 'core';
    if(item.basic)return 'basic';
    return item.installed?'installed':'available';
  }
  let filter=located?category(located):'core';
  let busy=false;
  const labels={core:'内置工具',basic:'基本工具',installed:'自定义（已安装）',available:'自定义（可安装）'};
  function control(label,onClick){
    const result=element('button',label,'plain');result.type='button';
    result.onclick=async()=>{
      if(busy)return;
      busy=true;result.disabled=true;
      try{await onClick();}catch(e){if(isCurrent())feedback.textContent=e.message;}
      finally{busy=false;result.disabled=false;}
    };
    return result;
  }
  async function change(item,op,extra={}){
    const result=await request('change',{id:item.name,op,...extra});
    if(!isCurrent())return;
    items=result.items;
    feedback.textContent=({uninstall:'已卸载',install:'已安装',edit:'修改已保存',enable:'已启用',disable:'已停用',reset:'已恢复原版'})[op]+' · '+item.name;
    draw();
  }
  async function edit(card,item){
    const details=item.kind==='skill'?await request('detail',{id:item.name}):{};
    if(!isCurrent() || !card.isConnected)return;
    const form=element('div',undefined,'extension-editor');
    const field=(text,value,rows)=>{
      const label=element('label',text),input=element('textarea');
      input.value=value;input.rows=rows;input.spellcheck=false;label.append(input);form.append(label);return input;
    };
    const desc=field('助理看到的描述',item.description,2);
    const skill=item.kind==='skill';
    if(!skill){
      const props=Object.keys(item.parameters.properties);
      form.append(element('small',props.length?'可设参数 · '+props.join('、'):'此工具没有输入参数。'));
    }
    const value=field(skill?'技能正文 · SKILL.md':'默认参数 · JSON',skill?details.content:JSON.stringify(item.defaults||{},null,2),skill?10:3);
    form.append(control('保存修改',async()=>{
      let defaults;
      if(!skill){try{defaults=JSON.parse(value.value);}catch{throw new Error('默认参数需要有效的 JSON 对象。');}}
      await change(item,'edit',{description:desc.value,...(skill?{content:value.value}:{defaults})});
    }),control('取消',draw));
    card.querySelector('.extension-actions').replaceWith(form);desc.focus();
  }
  function draw(){
    if(!isCurrent())return;
    panel.replaceChildren();
    const tabs=element('div',undefined,'extension-tabs');
    tabs.setAttribute('role','group');tabs.setAttribute('aria-label','扩展分类');
    const rows={basic:[],core:[],installed:[],available:[]};
    for(const item of items)rows[category(item)].push(item);
    for(const [key,label] of Object.entries(labels)){
      const tab=control(label+' · '+rows[key].length,()=>{filter=key;feedback.textContent='';draw();});
      tab.setAttribute('aria-pressed',String(filter===key));tabs.append(tab);
    }
    panel.append(tabs);
    if(filter==='core')panel.append(element('p','选择主 Agent 可用的工具，下一轮对话生效。子 Agent 使用各自的工具授权。'));
    if(filter==='basic'){
      const bundles=[
        ['安装对话记忆工具',['save_memory','recall_memories','update_memory','forget_memory']],
        ['安装文件处理工具',['list_documents','search_documents','read_document','save_document','create_office_file','create_artifact']]
      ];
      const group=element('div',undefined,'extension-actions extension-bundles');
      for(const [label,names] of bundles){
        const missing=rows.basic.filter(item=>!item.installed&&names.includes(item.name));
        if(!missing.length)continue;
        group.append(control(label,async()=>{
          for(const item of missing){
            const result=await request('change',{id:item.name,op:'install'});
            items=result.items;
            if(isCurrent())feedback.textContent='已安装 · '+item.name;
          }
          if(isCurrent())draw();
        }));
      }
      if(group.childElementCount)panel.append(group);
    }
    if(!rows[filter].length)panel.append(element('p',filter==='installed'?'此账号还没有安装自定义扩展。':'此分类下没有扩展。'));
    for(const item of rows[filter]){
      const card=element('article',undefined,'resource-card extension-card');
      card.dataset.name=item.name;
      const label=item.origin==='harness'?'DeepSeek Harness':item.builtin?'AWS · AgentCore':item.basic?'基本工具':item.kind==='skill'?'自定义技能':'自定义工具';
      card.append(element('small',label+' · '+(!item.installed?'可安装':item.enabled?'已启用':'已停用')),
        element('strong',item.basic||item.builtin||item.name),element('p',item.description));
      if(item.builtin||item.basic)card.append(element('code',item.name));
      if(item.source){
        const link=element('a','源版本 '+(item.version||item.revision.slice(0,8)));
        link.href=item.source;link.target='_blank';link.rel='noopener noreferrer';card.append(link);
      }
      const actions=element('div',undefined,'extension-actions');
      if(!item.installed)actions.append(control('安装',()=>change(item,'install')));
      else{
        if(!item.builtin)actions.append(control('编辑',()=>edit(card,item)));
        const toggle=control(item.enabled?'停用':'启用',()=>change(item,item.enabled?'disable':'enable'));
        toggle.setAttribute('aria-label',(item.enabled?'停用':'启用')+' '+(item.builtin||item.basic||item.name));
        actions.append(toggle);
        if(!item.builtin)actions.append(control('恢复原版',()=>change(item,'reset')),control('卸载',()=>change(item,'uninstall')));
      }
      if(actions.childElementCount)card.append(actions);
      panel.append(card);
    }
  }
  feedback.textContent='';draw();
  if(located){
    const target=Array.from(panel.querySelectorAll('article')).find(c=>c.dataset.name===initialName);
    if(target){target.tabIndex=-1;target.focus();target.scrollIntoView({block:'center'});}
  }
}
