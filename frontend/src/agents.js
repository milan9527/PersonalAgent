const node = (tag, text = '') => Object.assign(document.createElement(tag), {textContent:text});
const modes = {mention:'仅点名时调用',auto:'允许主助理自动调用',off:'已停用'};
const toolNames = {
  read_webpage:'阅读公开网页', search_web:'网页搜索', search_knowledge_base:'共享知识库',
  code_interpreter:'代码解释器', list_documents:'列出授权文件', read_document:'阅读授权文件',
  search_documents:'搜索授权文件', recall_memories:'检索我的长期记忆', list_inbox:'读取已同步邮件',
  list_agenda:'读取日程', find_free_slots:'查找空档', read_skill:'读取技能说明',
  a_stock_quote:'A 股行情', a_stock_kline:'A 股 K 线', list_capabilities:'列出可用工具'
};

export async function agentsView(panel, feedback, api, button, current, refresh) {
  const call = (op, data = {}) => api('personal', {action:'agents.' + op, ...data});
  const catalog = await call('list');
  if (!current()) return;
  feedback.textContent = catalog.items.length ? '' : '创建子 Agent 后，可以在对话里用 @名称 点名。每次执行都有独立的对话上下文。';

  function edit(item) {
    panel.replaceChildren();
    const form = node('form');
    form.className = 'workspace-editor agent-editor';
    form.append(node('h3', item ? '编辑子 Agent' : '创建子 Agent'));
    function field(title, tag, key, limit, required = false) {
      const label = node('label', title), input = node(tag);
      input.name = key;
      input.maxLength = limit;
      input.required = required;
      input.value = item?.[key] || '';
      label.append(input);
      form.append(label);
      return input;
    }
    const name = field('名称', 'input', 'name', 48, true);
    const role = field('职责与指令', 'textarea', 'instructions', 4000, true);
    role.placeholder = '例如：核对公告发布日期，引用原文并附来源。';
    const modeLabel = node('label','调用方式'), mode = node('select');
    for (const [key, title] of Object.entries(modes)) mode.add(new Option(title, key));
    mode.value = item?.mode || 'mention';
    modeLabel.append(mode);
    form.append(modeLabel);
    const when = field('何时适合调用', 'input', 'when', 480);
    mode.onchange = () => { when.required = mode.value === 'auto'; };
    mode.onchange();
    const output = field('输出格式', 'input', 'output', 600);
    output.placeholder = '例如：结论、依据、来源';

    function checks(title, options, selected) {
      const box = node('fieldset'), inputs = [];
      box.append(node('legend',title));
      if (!options.length) box.append(node('small','暂无可选项'));
      for (const [value, text] of options) {
        const label = node('label'), check = node('input');
        check.type = 'checkbox'; check.value = value; check.checked = selected?.includes(value) || false;
        label.append(check, document.createTextNode(text)); box.append(label); inputs.push(check);
      }
      form.append(box);
      return () => inputs.filter(i => i.checked).map(i => i.value);
    }
    const tools = checks('允许的工具',catalog.tools.map(t => [t,toolNames[t] || t]),item?.tools);
    const skills = checks('允许的技能',catalog.skills.map(s => [s,s]),item?.skills);
    const files = checks('授权参考文件（最多八份）',catalog.files.map(f => [f.id,f.title]),item?.fileIds);
    const attachLabel=node('label'), attach=node('input');
    attach.type='checkbox'; attach.checked=Boolean(item?.allowAttachment);
    attachLabel.append(attach,document.createTextNode('允许阅读用户随本轮对话附加的文件'));
    form.append(attachLabel);
    const info = node('p'); info.setAttribute('role','status');
    const save = node('button','保存'), cancel = button('取消',refresh);
    save.className = 'primary'; cancel.type = 'button';
    const actions = node('div'); actions.className = 'extension-actions'; actions.append(save,cancel);
    form.append(info,actions);
    const id = item?.id || crypto.randomUUID();
    form.onsubmit = async event => {
      event.preventDefault();
      const fileIds = files(), selectedTools = tools();
      if ((fileIds.length || attach.checked) && !selectedTools.includes('read_document')) {
        info.textContent = '请同时勾选「阅读授权文件」。'; return;
      }
      save.disabled = true;
      try {
        await call('save',{id,expected:item?.version || 0,definition:{name:name.value,instructions:role.value,
          when:when.value,output:output.value,mode:mode.value,tools:selectedTools,skills:skills(),fileIds,allowAttachment:attach.checked}});
        if (current()) await refresh();
      } catch (error) { info.textContent = error.message; }
      finally { save.disabled = false; }
    };
    panel.append(form); name.focus();
  }

  const create = button('创建子 Agent', () => edit()); create.className = 'primary'; panel.append(create);
  for (const item of catalog.items) {
    const card = node('article'); card.className = 'resource-card';
    card.append(node('strong',item.name),node('small',modes[item.mode]),node('p',item.instructions));
    if (item.mode !== 'off') card.append(button('在对话中使用', () => {
      document.dispatchEvent(new CustomEvent('workspace:compose',{detail:'@' + item.name + ' '}));
    }));
    card.append(button('编辑', () => edit(item)),button('删除', async () => {
      if (!window.confirm('删除「' + item.name + '」？')) return;
      await call('delete',{id:item.id,expected:item.version}); await refresh();
    }));
    panel.append(card);
  }
}
