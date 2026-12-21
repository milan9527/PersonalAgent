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
    'u=sys.argv[-1]',
    'print(json.dumps({"url":u,"status":"restricted" if u.endswith("/restricted") else "ok" if u.endswith(("/ok","/shell")) else "unavailable","needsRender":u.endswith("/shell"),"statusCode":403,"body":{"kind":"text","content":"fixture"}}))'
  ].join('\n'));
  function registry(question, names) {
    const definitions = new Map(), includes = [];
    writeFileSync(join(dir,'extensions.json'), JSON.stringify({webRequest:question, skills:{},
      tools:Object.fromEntries(names.map(n => [n,{}]))}));
    apply({web:{registerFetchProvider:p=>definitions.set('web_fetch',p)},tools:{register:tool=>definitions.set(tool.name,tool), include:part=>includes.push(part)}});
    return name => definitions.get(name) || includes.map(i=>i.get(name)).find(Boolean);
  }
  const both = ['web_fetch','read_webpage'];
  const urls = ['https://example.com/data','https://example.com/other','https://example.com/restricted'];
  const turn = registry('具体怎么实现的', both);
  assert.equal(turn('read_webpage'),undefined);
  await turn('web_fetch').fetch({url:'https://example.com/ok'});
  assert.equal(turn('read_webpage'),undefined);
  const shell = registry('读取网页',both);
  await shell('web_fetch').fetch({url:'https://example.com/shell'});
  assert.deepEqual(shell('read_webpage').parameters.properties.url.enum,['https://example.com/shell']);
  await turn('web_fetch').fetch({url:urls[2]});
  assert.equal(turn('read_webpage'),undefined);
  await turn('web_fetch').fetch({url:urls[0]});
  assert.deepEqual(turn('read_webpage').parameters.properties.url.enum,[urls[0]]);
  assert.equal(turn('read_webpage'),turn('read_webpage'));
  await assert.rejects(turn('read_webpage').execute({url:urls[1]}),/请先/);
  assert.equal(registry('继续查资料',both)('read_webpage'),undefined);
  assert.equal(registry('不用代码，读取网页正文',both)('read_webpage'),undefined);
  assert.ok(registry('请用浏览器打开网页',both)('read_webpage'));
  assert.equal(registry('不要用浏览器',both)('read_webpage'),undefined);
  assert.ok(registry('读取网页',['read_webpage'])('read_webpage'));
  assert.equal(registry('请用浏览器打开网页',['code_interpreter'])('read_webpage'),undefined);
});
