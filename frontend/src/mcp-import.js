const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);

export const mcpExample = JSON.stringify({
  mcpServers: {
    context7: {type: 'http', url: 'https://mcp.context7.com/mcp'},
    deepwiki: {type: 'http', url: 'https://mcp.deepwiki.com/mcp'}
  }
}, null, 2);

function connection(name, spec) {
  if (name.length < 1 || name.length > 60) throw new Error('连接名称须为 1 至 60 字。');
  if (!isObject(spec)) throw new Error('服务配置须为 JSON 对象。');
  if (spec.disabled === true || spec.enabled === false) throw new Error('此服务在配置中处于停用状态。');
  const transports = [spec.type, spec.transport].filter(value => value !== undefined);
  if (Object.hasOwn(spec, 'command') || Object.hasOwn(spec, 'args') ||
      transports.some(value => !['http', 'streamable-http', 'streamable_http'].includes(value))) {
    throw new Error('此配置需要公开 HTTPS Streamable HTTP 地址。');
  }
  const url = typeof spec.url === 'string' ? spec.url.trim() : '';
  let target;
  try {target = new URL(url);} catch {}
  if (!target || !url.startsWith('https://') || /[\s\\#]/u.test(url) || url.length > 2048 ||
      target.username || target.password || target.port) {
    throw new Error('请输入公开 HTTPS 地址，端口使用 443。');
  }
  let token = '';
  if (spec.headers !== undefined) {
    if (!isObject(spec.headers)) throw new Error('headers 须为 JSON 对象。');
    const headers = Object.entries(spec.headers);
    if (headers.length) {
      const [[key, value]] = headers;
      if (headers.length !== 1 || key.toLowerCase() !== 'authorization') {
        throw new Error('当前支持 Authorization: Bearer 请求头。');
      }
      token = typeof value === 'string' ? (/^Bearer +([A-Za-z0-9._~+/=-]{1,8192})$/i.exec(value.trim())?.[1] || '') : '';
      if (!token) throw new Error('Authorization 须使用有效的 Bearer Token。');
    }
  }
  return {name, url, token};
}

export function parseMcpImport(text) {
  let data;
  try {data = JSON.parse(text);} catch {throw new Error('JSON 格式有误，请检查引号、括号和逗号。');}
  if (!isObject(data) || Object.hasOwn(data, 'mcpServers') === Object.hasOwn(data, 'servers')) {
    throw new Error('请提供包含 mcpServers 或 servers 的 JSON 配置。');
  }
  const format = Object.hasOwn(data, 'mcpServers') ? 'mcpServers' : 'servers';
  const servers = data[format];
  if (!isObject(servers)) throw new Error('服务列表须为 JSON 对象。');
  const entries = Object.entries(servers);
  if (entries.length < 1 || entries.length > 12) throw new Error('每次请输入 1 至 12 个 MCP 服务。');
  const seen = new Set();
  const connections = entries.map(([key, spec]) => {
    const name = key.trim(), folded = name.toLowerCase();
    try {
      if (seen.has(folded)) throw new Error('JSON 中有重复的连接名称。');
      const config = connection(name, spec);
      seen.add(folded);
      return {key, spec, name, config};
    } catch (error) {
      return {key, spec, name, error: error.message};
    }
  });
  return {format, connections};
}
