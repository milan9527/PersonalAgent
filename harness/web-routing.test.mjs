import assert from 'node:assert/strict';
import {mkdirSync, mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import {apply} from './calendar-tools.mjs';

test('public interpreter gates Browser per URL, turn and role', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'personal-web-'));
  t.after(() => rmSync(dir, {recursive:true, force:true}));
  const env = {PERSONAL_ASSISTANT_TURN:dir, PERSONAL_DOCUMENT_DIR:join(dir,'docs'),
    PERSONAL_APP_ROOT:dir, CODE_INTERPRETER_ID:'test', ENABLE_BROWSER:'1'};
  const previous = process.env;
  process.env = {...previous,...env};
  t.after(() => { process.env = previous; });
  writeFileSync(join(dir,'agenda.json'),'[]');
  mkdirSync(join(dir,'harness'));
  writeFileSync(join(dir,'harness/extensions.py'), [
    'import sys,json',
    'p=json.loads(sys.argv[-1])',
    'print(json.dumps({"status":"restricted" if p.get("url","").endswith("/restricted") else "unavailable"}))'
  ].join('\n'));
  function registry(question, names) {
    const definitions = new Map(), includes = [];
    writeFileSync(join(dir,'extensions.json'), JSON.stringify({webRequest:question, skills:{},
      tools:Object.fromEntries(names.map(n => [n,{}]))}));
    apply({tools:{register:tool=>definitions.set(tool.name,tool), include:part=>includes.push(part)}});
    return name => definitions.get(name) || includes.map(i=>i.get(name)).find(Boolean);
  }
  const both = ['code_interpreter','read_webpage'];
  const urls = ['https://example.com/data','https://example.com/other','https://example.com/restricted'];
  const turn = registry('具体怎么实现的', both);
  assert.equal(turn('read_webpage'),undefined);
  await turn('code_interpreter').execute({code:'print(1)'});
  await turn('code_interpreter').execute({url:urls[2]});
  assert.equal(turn('read_webpage'),undefined);
  await turn('code_interpreter').execute({url:urls[0]});
  assert.deepEqual(turn('read_webpage').parameters.properties.url.enum,[urls[0]]);
  assert.equal(turn('read_webpage'),turn('read_webpage'));
  await assert.rejects(turn('read_webpage').execute({url:urls[1]}),/请先/);
  assert.equal(registry('继续查资料',both)('read_webpage'),undefined);
  assert.ok(registry('请用浏览器打开网页',both)('read_webpage'));
  assert.equal(registry('不要用浏览器',both)('read_webpage'),undefined);
  assert.ok(registry('读取网页',['read_webpage'])('read_webpage'));
  assert.equal(registry('请用浏览器打开网页',['code_interpreter'])('read_webpage'),undefined);
});
