import assert from 'node:assert/strict';
import {mkdirSync, mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import {apply} from './calendar-tools.mjs';

test('native Web Fetch gates Browser per URL, turn and role', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'personal-web-'));
  t.after(() => rmSync(dir, {recursive:true, force:true}));
  const env = {PERSONAL_ASSISTANT_TURN:dir, PERSONAL_DOCUMENT_DIR:join(dir,'docs'),
    PERSONAL_APP_ROOT:dir, CODE_INTERPRETER_ID:'test', ENABLE_BROWSER:'1'};
  const previous = process.env;
  process.env = {...previous,...env};
  t.after(() => { process.env = previous; });
  writeFileSync(join(dir,'agenda.json'),'[]');
  mkdirSync(join(dir,'harness'));
  writeFileSync(join(dir,'harness/web.py'), [
    'import sys,json',
    'from pathlib import Path',
    'u=sys.argv[-1]',
    'route=u.rsplit("/",1)[-1]',
    'if route=="dns": print(json.dumps({"status":"unavailable","message":"DNS failure"})); sys.exit()',
    'status=int(route) if route.isdigit() else 200',
    'target=u.replace("/redirect","/shell")',
    'render=target.endswith("/shell") and not Path("static-ready").exists()',
    'print(json.dumps({"url":target,"status":"ok" if status==200 else "unavailable","needsRender":render,"statusCode":status,"body":{"kind":"text","content":"fixture"}}))'
  ].join('\n'));
  function registry(question, names) {
    const definitions = new Map(), includes = [];
    writeFileSync(join(dir,'extensions.json'), JSON.stringify({webRequest:question, skills:{},
      tools:Object.fromEntries(names.map(n => [n,{}]))}));
    apply({web:{registerFetchProvider:p=>definitions.set('web_fetch',p)},tools:{register:tool=>definitions.set(tool.name,tool), include:part=>includes.push(part)}});
    return name => definitions.get(name) || includes.map(i=>i.get(name)).find(Boolean);
  }
  const both = ['web_fetch','read_webpage'];
  const site = 'https://example.com/';
  const turn = registry('具体怎么实现的', both);
  assert.equal(turn('read_webpage'),undefined);
  await turn('web_fetch').fetch({url:'https://example.com/ok'});
  assert.equal(turn('read_webpage'),undefined);
  for (const status of [404,410,403,429,500]) {
    await assert.rejects(turn('web_fetch').fetch({url:site+status}),new RegExp('HTTP '+status));
    assert.equal(turn('read_webpage'),undefined);
  }
  await assert.rejects(turn('web_fetch').fetch({url:site+'dns'}),/DNS/);
  assert.equal(turn('read_webpage'),undefined);
  const shell = registry('读取网页',both);
  await shell('web_fetch').fetch({url:site+'redirect'});
  const browser = shell('read_webpage');
  assert.deepEqual(browser.parameters.properties.url.enum,[site+'redirect',site+'shell']);
  await assert.rejects(browser.execute({url:site+'404'}),/没有待渲染/);
  assert.equal(turn('read_webpage'),undefined);
  await browser.execute({url:site+'shell'});
  assert.equal(shell('read_webpage'),undefined);
  await shell('web_fetch').fetch({url:site+'redirect'});
  writeFileSync(join(dir,'static-ready'),'');
  await shell('web_fetch').fetch({url:site+'shell'});
  assert.equal(shell('read_webpage'),undefined);
  await assert.rejects(browser.execute({url:site+'redirect'}),/没有待渲染/);
  assert.equal(registry('继续查资料',both)('read_webpage'),undefined);
  assert.equal(registry('不用代码，读取网页正文',both)('read_webpage'),undefined);
  assert.ok(registry('请用浏览器打开网页',both)('read_webpage'));
  assert.equal(registry('不要用浏览器',both)('read_webpage'),undefined);
  assert.equal(registry('请运行 Python，不需要调用browser',both)('read_webpage'),undefined);
  assert.ok(registry('读取网页',['read_webpage'])('read_webpage'));
  assert.equal(registry('请用浏览器打开网页',['code_interpreter'])('read_webpage'),undefined);
});
