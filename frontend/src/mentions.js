// A mention can follow Chinese text directly. Skip @ inside an email address.
export function mentionAt(text, caret) {
  const before = text.slice(0, caret);
  const start = Math.max(before.lastIndexOf('@'), before.lastIndexOf('＠'));
  if (start < 0 || /[a-z\d._%+-]$/i.test(before.slice(0, start))) return null;
  const query = before.slice(start + 1);
  if (query.length > 48 || /[\r\n\t]|^\s|\s$/u.test(query)) return null;
  return {start, query};
}

export function insertMention(input, token, name, agents) {
  let end = input.selectionStart;
  const rest = input.value.slice(token.start + 1).toLowerCase();
  // If the caret is inside an existing name, replace the whole name.
  for (const agent of agents) {
    const existing = agent.name.toLowerCase();
    if (rest.startsWith(existing) && /^(?:$|[\s,:;!?，。：；、！？])/.test(rest.slice(existing.length))) {
      end = Math.max(end, token.start + 1 + agent.name.length);
    }
  }
  if (input.value[end] === ' ') end++;
  input.setRangeText('@' + name + ' ', token.start, end, 'end');
}

export function initMentions(input, api) {
  const panel = document.querySelector('#mention-picker');
  const list = document.querySelector('#mention-options');
  const notice = document.querySelector('#mention-feedback');
  input.setAttribute('aria-controls', list.id);
  input.setAttribute('aria-autocomplete', 'list');
  input.setAttribute('aria-haspopup', 'listbox');
  let agents = [], matches = [], selected = 0, freshUntil = 0, pending, failed = false, composing = false;

  function close() {
    panel.hidden = true;
    input.removeAttribute('aria-activedescendant');
  }
  function token() {
    if (input.readOnly || composing || input.selectionStart !== input.selectionEnd) return null;
    return mentionAt(input.value, input.selectionStart);
  }
  function choose(agent) {
    const at = token();
    if (at && agent) {
      insertMention(input, at, agent.name, agents);
      input.focus();
    }
    close();
  }
  function highlight(index, scroll = false) {
    const old = list.children[selected];
    if (old) old.setAttribute('aria-selected', 'false');
    selected = index;
    const row = list.children[index];
    if (!row) { input.removeAttribute('aria-activedescendant'); return; }
    row.setAttribute('aria-selected', 'true');
    input.setAttribute('aria-activedescendant', row.id);
    if (scroll) row.scrollIntoView({block:'nearest'});
  }
  function draw() {
    const at = token();
    if (!at) return close();
    list.replaceChildren(); notice.replaceChildren();
    const query = at.query.toLowerCase();
    matches = agents.filter(agent => agent.name.toLowerCase().includes(query));
    if (matches.length === 0 && /[\s,:;!?，。：；、！？]/u.test(query)) return close();
    for (const agent of matches) {
      const row = document.createElement('div'), name = document.createElement('strong'), description = document.createElement('small');
      row.id = 'mention-' + agent.id; row.setAttribute('role','option');
      row.setAttribute('aria-selected','false');
      name.textContent = agent.name; description.textContent = agent.description;
      row.append(name, description); row.onclick = () => choose(agent);
      list.append(row);
    }
    if (!matches.length) {
      if (pending) notice.textContent = '正在读取子 Agent…';
      else if (failed) {
        const retry = document.createElement('button');
        retry.type = 'button'; retry.className = 'link'; retry.textContent = '重试';
        retry.onclick = () => { input.focus(); load(); draw(); };
        notice.append('暂时无法读取子 Agent。', retry);
      } else if (agents.length) notice.textContent = '没有匹配的子 Agent';
      else {
        const link = document.createElement('a'); link.href = '#agents'; link.textContent = '我的 Agent';
        notice.append('当前账号暂无已启用的子 Agent。', link);
      }
    }
    highlight(0);
    panel.hidden = false;
  }
  function load() {
    if (pending || Date.now() < freshUntil) return;
    failed = false; agents = [];
    const request = api('personal', {action:'agents.mentions'});
    pending = request;
    request.then(result => {
      if (pending !== request) return;
      agents = result.items; freshUntil = Date.now() + 60000;
    }).catch(() => {
      if (pending === request) { agents = []; failed = true; }
    }).finally(() => {
      if (pending !== request) return;
      pending = null;
      if (!panel.hidden) draw();
    });
  }
  function update() {
    if (!token()) return close();
    load(); draw();
  }
  input.addEventListener('focus', () => { load(); update(); });
  input.addEventListener('input', update);
  input.addEventListener('click', update);
  input.addEventListener('keyup', event => {
    if (['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) update();
  });
  input.addEventListener('compositionstart', () => { composing = true; close(); });
  input.addEventListener('compositionend', () => { composing = false; update(); });
  input.addEventListener('keydown', event => {
    if (panel.hidden || event.isComposing || event.keyCode === 229 || composing ||
        event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    if (event.key === 'Escape') { event.preventDefault(); close(); return; }
    if (!matches.length) return;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      highlight((selected + (event.key === 'ArrowDown' ? 1 : -1) + matches.length) % matches.length, true);
    } else if (event.key === 'Enter') {
      event.preventDefault(); choose(matches[selected]);
    }
  });
  panel.addEventListener('mousedown', event => event.preventDefault());
  function leave(event) { if (!panel.contains(event.relatedTarget) && event.relatedTarget !== input) close(); }
  input.addEventListener('blur', leave); panel.addEventListener('focusout', leave);
  document.addEventListener('workspace:view', close);
  document.addEventListener('workspace:agents-changed', () => {
    freshUntil = 0; pending = null; agents = [];
    if (!panel.hidden) update();
  });
  document.addEventListener('visibilitychange', () => { if (document.hidden) { freshUntil = 0; close(); } });
  document.addEventListener('workspace:agent-list', event => {
    pending = null; failed = false; freshUntil = Date.now() + 60000;
    agents = event.detail.filter(a => a.mode !== 'off').map(a => ({id:a.id, name:a.name, description:a.instructions.slice(0,100)}));
    if (!panel.hidden) draw();
  });
  return {close};
}
