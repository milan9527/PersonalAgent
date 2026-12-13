const pad = value => String(value).padStart(2, '0');
export const dayOf = date => [date.getFullYear(), pad(date.getMonth() + 1), pad(date.getDate())].join('-');
export const timeOf = date => [pad(date.getHours()), pad(date.getMinutes())].join(':');

export function plusDays(day, count) {
  const date = new Date(day + 'T12:00:00');
  date.setDate(date.getDate() + count);
  return dayOf(date);
}

export function boundaries(event) {
  const last = event.endDate || event.date;
  return event.time
    ? [event.date + 'T' + event.time, last + 'T' + event.endTime]
    : [event.date + 'T00:00', plusDays(last, 1) + 'T00:00'];
}

export function validate(event) {
  if (!event.title.trim()) return '请填写日程名称。';
  if (!event.date) return '请补全开始日期。';
  for (const day of [event.date, event.endDate].filter(Boolean)) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || plusDays(day, 0) !== day) return '请填写有效的日期。';
  }
  for (const time of [event.time, event.endTime].filter(Boolean)) {
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(time)) return '请填写有效的 24 小时时间。';
  }
  if (event.endDate && event.endDate < event.date) return '结束日期早于开始日期。';
  if (Boolean(event.time) !== Boolean(event.endTime)) return '请同时填写开始、结束时间，或将两项留空作为全天日程。';
  const [start, end] = boundaries(event);
  return end <= start ? '结束时间须晚于开始时间，跨天活动请填写结束日期。' : '';
}

export function conflicts(event, agenda) {
  if (validate(event)) return [];
  const [start, end] = boundaries(event);
  return agenda.filter(other => {
    const [otherStart, otherEnd] = boundaries(other);
    return start < otherEnd && otherStart < end;
  });
}

export function eventKey(event) {
  return JSON.stringify([event.title.trim().normalize('NFKC'), ...boundaries(event)]);
}

