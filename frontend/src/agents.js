import {uploadDocument} from './documents.js';

const node = (tag, text = '') => Object.assign(document.createElement(tag), {textContent:text});
const modes = {mention:'仅点名时调用',auto:'允许主助理自动调用',off:'已停用'};
const toolNames = {
  read_webpage:'阅读公开网页', search_web:'网页搜索', search_knowledge_base:'共享知识库',
  web_fetch:'提取网页正文', code_interpreter:'代码解释器', list_documents:'列出授权文件', read_document:'阅读授权文件',
  search_documents:'搜索授权文件', recall_memories:'检索我的长期记忆', list_inbox:'读取已同步邮件',
  list_agenda:'读取日程', find_free_slots:'查找空档', read_skill:'读取技能说明',
  a_stock_quote:'A 股行情', a_stock_kline:'A 股 K 线', list_capabilities:'列出可用工具'
};

export async function agentsView(panel, feedback, api, button, current, refresh) {
  const call = (op, data = {}) => api('personal', {action:'agents.' + op, ...data});
  const catalog = await call('list');
  if (!current()) return;
  document.dispatchEvent(new CustomEvent('workspace:agent-list', {detail:catalog.items}));
  feedback.textContent = catalog.items.length ? '' : '创建子 Agent 后，主助理会按职责自动委派，也可以在对话里输入 @ 点名。';

  function edit(item) {
    panel.replaceChildren();
    feedback.textContent = '';
    const form = node('form');
    form.className = 'workspace-editor agent-editor';
    form.append(node('h3', item ? '编辑子 Agent' : '创建子 Agent'));

    function labelled(title, input, parent = form) {
      const label = node('label', title);
      label.append(input); parent.append(label);
      return input;
    }

    let name, role, mode, description, documentSelect, upload;
    let fromDocument = false;
    if (item) {
      name = labelled('名称', node('input'));
      name.required = true; name.maxLength = 48; name.value = item.name;
      role = labelled('职责', node('textarea'));
      role.required = true; role.maxLength = 4800;
      role.value = [item.instructions,item.output].filter(Boolean).join('\n');
    } else {
      const tabs = node('div'); tabs.className = 'extension-tabs';
      const textBox = node('div'), docBox = node('div');
      const textTab = button('一句话生成', () => switchSource(false));
      const docTab = button('从文档生成', () => switchSource(true));
      tabs.append(textTab, docTab); form.append(tabs, textBox, docBox);
      description = labelled('你希望 Agent 做什么？', node('textarea'), textBox);
      description.maxLength = 4000;
      description.placeholder = '例如：帮我审阅采购合同，找出付款条件和交付条款中的风险。';
      documentSelect = labelled('从我的文件选择', node('select'), docBox);
      documentSelect.add(new Option('选择文档', ''));
      for (const doc of catalog.files) documentSelect.add(new Option(doc.title, doc.id));
      upload = node('input'); upload.type = 'file';
      labelled('或上传文档', upload, docBox);
      docBox.append(node('small','根据文档正文提炼职责和工作步骤。上传的文档会保存在「我的文件」。'));
      upload.onchange = () => { if (upload.files.length) documentSelect.value = ''; };
      documentSelect.onchange = () => { if (documentSelect.value) upload.value = ''; };
      function switchSource(useDoc) {
        fromDocument = useDoc;
        textBox.hidden = useDoc; docBox.hidden = !useDoc; description.required = !useDoc;
        textTab.setAttribute('aria-pressed', String(!useDoc)); docTab.setAttribute('aria-pressed', String(useDoc));
      }
      switchSource(false);
    }

    const options = node('details'); options.className = 'agent-options';
    options.append(node('summary', '工具、技能和文件权限（可选）'));
    form.append(options);
    function checks(title, entries, selected) {
      const box = node('fieldset'), inputs = [];
      box.append(node('legend',title));
      if (!entries.length) box.append(node('small','暂无可选项'));
      for (const [value, text] of entries) {
        const label = node('label'), check = node('input');
        check.type = 'checkbox'; check.value = value; check.checked = selected?.includes(value) || false;
        label.append(check, document.createTextNode(text)); box.append(label); inputs.push(check);
      }
      options.append(box);
      return () => inputs.filter(i => i.checked).map(i => i.value);
    }
    const tools = checks('工具', catalog.tools.map(t => [t,toolNames[t] || catalog.mcpTools?.[t] || t]), item?.tools);
    const skills = checks('技能', catalog.skills.map(s => [s,s]), item?.skills);
    let files = () => [], attachment;
    if (catalog.tools.includes('read_document')) {
      files = checks('运行时可读的参考文件（最多八份）', catalog.files.map(f => [f.id,f.title]), item?.fileIds);
      attachment = node('input'); attachment.type = 'checkbox'; attachment.checked = Boolean(item?.allowAttachment);
      labelled('允许阅读本轮对话的附件', attachment, options);
    }
    if (item) {
      mode = labelled('状态', node('select'));
      for (const [key, title] of Object.entries(modes)) mode.add(new Option(title, key));
      mode.value = item.mode;
    }

    const info = node('p'); info.setAttribute('role','status');
    const save = node('button',item ? '保存' : '生成 Agent'), cancel = button('取消',refresh);
    save.type = 'submit'; save.className = 'primary';
    const actions = node('div'); actions.className = 'extension-actions'; actions.append(save,cancel);
    form.append(info,actions);
    const id = item?.id || crypto.randomUUID();
    form.onsubmit = async event => {
      event.preventDefault();
      if (save.disabled) return;
      const fileIds = files(), selectedTools = tools();
      if (fileIds.length > 8) { info.textContent = '最多选择八份运行时参考文件。'; return; }
      const allowAttachment = Boolean(attachment?.checked);
      if ((fileIds.length || allowAttachment) && !selectedTools.includes('read_document')) selectedTools.push('read_document');
      const definition = {tools:selectedTools, skills:skills(), fileIds, allowAttachment};
      if (!item && fromDocument && !documentSelect.value && !upload.files.length) {
        info.textContent = '请选择或上传一份文档。'; documentSelect.focus(); return;
      }
      const controls = [...form.elements].filter(el => !el.disabled);
      controls.forEach(el => { el.disabled = true; }); form.setAttribute('aria-busy','true');
      try {
        if (item) {
          await call('save',{id,expected:item.version,definition:{...definition,name:name.value,instructions:role.value,mode:mode.value}});
        } else {
          if (fromDocument && upload.files.length) {
            const doc = await uploadDocument(api, upload.files[0], value => { info.textContent = '正在上传文档 ' + value + '%'; });
            documentSelect.add(new Option(doc.title, doc.id)); documentSelect.value = doc.id; upload.value = '';
          }
          info.textContent = fromDocument ? '正在阅读文档并生成 Agent…' : '正在生成 Agent…';
          await call('generate', {id, definition, ...(fromDocument ? {fileId:documentSelect.value} : {text:description.value.trim()})});
        }
        document.dispatchEvent(new Event('workspace:agents-changed'));
        if (current()) await refresh();
      } catch (error) { info.textContent = error.message; }
      finally { controls.forEach(el => { el.disabled = false; }); form.removeAttribute('aria-busy'); }
    };
    panel.append(form); (item ? name : description).focus();
  }

  const create = button('创建子 Agent', () => edit()); create.className = 'primary'; panel.append(create);
  for (const item of catalog.items.slice().reverse()) {
    const card = node('article'); card.className = 'resource-card';
    card.append(node('strong',item.name),node('small',modes[item.mode]),node('p',item.instructions));
    if (item.mode !== 'off') card.append(button('在对话中使用', () => {
      document.dispatchEvent(new CustomEvent('workspace:compose',{detail:'@' + item.name + ' '}));
    }));
    card.append(button('编辑', () => edit(item)),button('删除', async () => {
      if (!window.confirm('删除「' + item.name + '」？')) return;
      await call('delete',{id:item.id,expected:item.version});
      document.dispatchEvent(new Event('workspace:agents-changed'));
      await refresh();
    }));
    panel.append(card);
  }
}
