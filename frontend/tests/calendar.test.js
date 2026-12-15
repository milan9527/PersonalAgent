import assert from 'node:assert/strict';
import test from 'node:test';
import ICAL from 'ical.js';
import { conflicts, eventKey, extract, toCalendar, validate } from '../src/calendar.js';

const sunday = new Date(2026, 11, 13, 10);

test('two notices retain their source and resolve the implied afternoon end', () => {
  const notices = extract('明天下午三点到四点，和设计组评审新版首页。\n后天 10:00–11:30 到学校礼堂参加家长会。', sunday);
  assert.deepEqual(notices.map(e => [e.title, e.date, e.time, e.endTime]), [
    ['和设计组评审新版首页', '2026-12-14', '15:00', '16:00'],
    ['到学校礼堂参加家长会', '2026-12-15', '10:00', '11:30']
  ]);
  assert.match(notices[0].source, /明天下午三点到四点/);
});

test('resolve a named week from Sunday and an explicit parenthesized date', () => {
  for (const text of ['下周五下午两点讨论', '12月18日（周五）14:00 讨论']) {
    const events = extract(text, sunday);
    assert.deepEqual(events.map(e => [e.date, e.time, e.title]), [['2026-12-18', '14:00', '讨论']]);
  }
});

test('clock-only input needs a date; unrelated text yields no draft', () => {
  const [event] = extract('下午两点开会', sunday);
  assert.equal(event.date, '');
  assert.ok(validate(event));
  assert.deepEqual(extract('请查收文档。', sunday), []);
});

test('two dates separated by a comma belong to distinct activities', () => {
  assert.deepEqual(extract('明天上午十点开产品会，后天下午两点交方案', sunday).map(e => e.title),
    ['开产品会', '交方案']);
  assert.equal(extract('明天，15:00 项目讨论', sunday).length, 1);
});

test('late events roll into the next day', () => {
  const [event] = extract('明晚23:50维护', sunday);
  assert.deepEqual([event.date, event.time, event.endDate, event.endTime],
    ['2026-12-14', '23:50', '2026-12-15', '00:20']);
  assert.equal(validate(event), '');
});

test('overlap uses exclusive endpoints, duplicate keys normalize whitespace', () => {
  const [event] = extract('明天 10:00–11:00 复盘', sunday);
  const adjacent = { ...event, time: '11:00', endTime: '12:00' };
  const allDay = { ...event, time: '', endTime: '' };
  assert.deepEqual(conflicts(event, [adjacent, allDay]), [allDay]);
  assert.equal(eventKey(event), eventKey({ ...event, title: ' 复盘 ' }));
  assert.ok(validate({ ...event, endTime: '09:00' }));
});

test('ICS round-trips Chinese titles, alarms, all-day ranges and stable UIDs', () => {
  const [allDay] = extract('12月31日到1月2日放假', sunday);
  const [timed] = extract('明天15:00–16:00 开会', sunday);
  const title = '年度,总结;报告'.repeat(12);
  const data = [allDay, timed].map((e, i) => ({ ...e, id: String(i), created: sunday, title, reminder: i ? 15 : null }));
  const ics = toCalendar(data);
  const components = new ICAL.Component(ICAL.parse(ics)).getAllSubcomponents('vevent');
  const [a, b] = components.map(c => new ICAL.Event(c));
  assert.equal(a.startDate.toString(), '2026-12-31');
  assert.equal(a.endDate.toString(), '2027-01-03');
  assert.equal(a.startDate.isDate, true);
  assert.equal(a.summary, title);
  assert.equal(b.startDate.toString(), '2026-12-14T15:00:00');
  assert.equal(b.uid, '1@notice-calendar.local');
  assert.equal(components[0].getAllSubcomponents('valarm').length, 0);
  assert.equal(components[1].getFirstSubcomponent('valarm').getFirstPropertyValue('trigger').toSeconds(), -900);
});
