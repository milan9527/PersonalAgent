import { zh } from 'chrono-node';
import ICAL from 'ical.js';

import { boundaries, dayOf, timeOf, plusDays } from '../../shared/event.js';
export { conflicts, eventKey, validate } from '../../shared/event.js';

// Resolve named weeks using a Monday start, including when today is Sunday.
function normalizeWeeks(text, now) {
  return text.replace(/(本|这|下|上)(?:个)?(?:星期|周|礼拜)([一二三四五六日天])/g, (_, week, weekday) => {
    const days = '一二三四五六日'.indexOf(weekday.replace('天', '日'));
    const shift = week === '下' ? 7 : week === '上' ? -7 : 0;
    const day = plusDays(dayOf(now), shift + days - (now.getDay() + 6) % 7);
    return day.replace(/^(\d+)-(\d+)-(\d+)$/, '$1年$2月$3日');
  });
}

function proposals(source, now) {
  const text = normalizeWeeks(source, now)
    .replace(/([今明后])([早晚])(?=\s*[0-9一二两三四五六七八九十])/g, (_, day, period) =>
      day + '天' + (period === '早' ? '早上' : '晚上'))
    .replace(/(?:下午|晚上|傍晚)\s*(?=(?:1[3-9]|2[0-3])[:：点时])/g, ' ')
    .replace(/(\d+月\d+[日号]|\d{4}-\d{2}-\d{2})\s*[（(]?\s*(?:周|星期)[一二三四五六日天]\s*[）)]?/g, '$1 ');
  const matches = zh.parse(text, now, { forwardDate: true }).filter(match =>
    !/^(早|晚|夜|上午|中午|下午|晚上|早上)$/.test(match.text.trim()));
  const cuts = [0];
  for (let index = 1; index < matches.length; index++) {
    const previous = matches[index - 1];
    const from = previous.index + previous.text.length;
    const between = text.slice(from, matches[index].index);
    const comma = Math.max(between.lastIndexOf('，'), between.lastIndexOf(','));
    cuts.push(comma < 0 ? matches[index].index : from + comma + 1);
  }
  cuts.push(text.length);
  return matches.map((match, index) => {
    const after = match.index + match.text.length;
    const next = cuts[index + 1];
    const before = text.slice(cuts[index], match.index);
    const clean = part => part.replace(/^[\s，,：:、。]+|[\s，,：:、。]+$/g, '').trim();
    const prefix = clean(before).replace(/^(?:会议通知|通知|提醒)[：:]?\s*/, '');
    const suffix = clean(text.slice(after, next)).replace(/^全天\s*/, '');
    const title = [prefix, suffix].filter(Boolean).join(' ').slice(0, 240);
    const start = match.start.date();
    const dated = match.start.isCertain('day') || match.start.isCertain('weekday');
    const timed = match.start.isCertain('hour');
    const end = match.end?.date() ?? new Date(start.getTime() + (timed ? 30 * 60000 : 0));
    // In “下午三点到四点”, the second hour inherits the afternoon.
    if (match.end && !match.end.isCertain('day') && !match.end.isCertain('meridiem') &&
        /(?:下午|晚上|傍晚).*?[到至]\s*[一二两三四五六七八九十]+点/.test(match.text) &&
        start.getHours() >= 12 && end.getHours() < 12 && end.getHours() + 12 >= start.getHours()) {
      end.setFullYear(start.getFullYear(), start.getMonth(), start.getDate());
      end.setHours(end.getHours() + 12);
    }
    return {
      title, source, date: dated ? dayOf(start) : '', time: timed ? timeOf(start) : '',
      endDate: dated && dayOf(end) !== dayOf(start) ? dayOf(end) : '',
      endTime: timed ? timeOf(end) : '',
      hint: /每(?:天|周|星期|月|年)/.test(source) ? '这是一条重复安排，本次仅生成单次日程。' : !dated ? '原文未明确日期，请补全。' : timed && !match.end ? '原文未写结束时间，暂按 30 分钟预填。' :
        !timed ? '原文未提供具体时刻，按全天预填。' : ''
    };
  });
}

export function extract(text, now = new Date()) {
  return text.split(/[。！？!?\n；;]/)
    .map(sentence => sentence.trim())
    .filter(Boolean)
    .flatMap(sentence => proposals(sentence, now));
}

export function toCalendar(events) {
  const calendar = new ICAL.Component('vcalendar');
  calendar.addPropertyWithValue('prodid', '-//Notice Calendar//ZH');
  calendar.addPropertyWithValue('version', '2.0');
  for (const data of events) {
    const component = new ICAL.Component('vevent');
    const event = new ICAL.Event(component);
    const [start, end] = boundaries(data);
    // Floating wall times match the times reviewed by the user. Date-only
    // events in iCalendar have an exclusive end date.
    event.startDate = ICAL.Time.fromString(data.time ? start + ':00' : start.slice(0, 10));
    event.endDate = ICAL.Time.fromString(data.time ? end + ':00' : end.slice(0, 10));
    event.uid = data.id + '@notice-calendar.local';
    event.summary = data.title;
    component.addPropertyWithValue('dtstamp', ICAL.Time.fromJSDate(new Date(data.created), true));
    if (data.reminder !== null) {
      const alarm = new ICAL.Component('valarm');
      alarm.addPropertyWithValue('action', 'DISPLAY');
      alarm.addPropertyWithValue('description', data.title);
      alarm.addPropertyWithValue('trigger', ICAL.Duration.fromSeconds(-data.reminder * 60));
      component.addSubcomponent(alarm);
    }
    calendar.addSubcomponent(component);
  }
  return calendar.toString() + '\r\n';
}
