import test from 'node:test';
import assert from 'node:assert/strict';
import {mentionAt, insertMention} from '../src/mentions.js';

test('finds the active @ at the caret, including full-width or multiple mentions', () => {
  const text = '请@资料核对，和＠采购';
  assert.deepEqual(mentionAt(text,text.length), {start:text.indexOf('＠'),query:'采购'});
  assert.deepEqual(mentionAt('要 @Office A 的意见',11), {start:2,query:'Office A'});
  for (const ended of ['hello@example.com','@核对 ','@核对\n另一行','普通文本']) {
    assert.equal(mentionAt(ended,ended.length),null);
  }
});

test('inserts a canonical mention without damaging preceding or following draft text', () => {
  const agents = [{name:'采购'},{name:'采购 2'}];
  function replace(value, caret) {
    const input = {value,selectionStart:caret,setRangeText(text,start,end,mode) {
      assert.equal(mode,'end');
      this.value = this.value.slice(0,start) + text + this.value.slice(end);
      this.selectionStart = start + text.length;
    }};
    insertMention(input,mentionAt(value,caret),'审阅',agents);
    return input;
  }
  assert.equal(replace('请＠采核对报告',3).value,'请@审阅 核对报告');
  const edited = replace('@采购 2 请核对',2);
  assert.equal(edited.value,'@审阅 请核对');
  assert.equal(edited.selectionStart,4);
});
