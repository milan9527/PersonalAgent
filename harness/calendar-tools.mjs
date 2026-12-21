// Cordis plugin loaded by the official dsh runtime.
import { readFileSync, appendFileSync, writeFileSync, mkdirSync, renameSync } from 'node:fs';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
const runFile = promisify(execFile);
import { randomUUID } from 'node:crypto';
import { join } from 'node:path';
import { conflicts, eventKey, validate } from '../shared/event.js';

export const name = 'personal-calendar';
export const inject = ['tools'];

const textField = description => ({ type: 'string', description });

function browserMode(question) {
  if (/(?:不要|不用|不需要|不必|不使用|避免|禁止|无需|别).{0,8}(?:浏览器|browser)|(?:without|avoid|do not use|don't use|no need to use) (?:the |a )?browser/i.test(question)) return 'off';
  if (/(?:用|使用|通过|调用|打开)\s*(?:AgentCore\s*)?(?:浏览器|browser)|(?:用|需要|必须).{0,8}(?:JS|JavaScript)\s*渲染|(?:use|using|with|in) (?:a |the |agentcore )?browser/i.test(question)) return 'direct';
  return 'static';
}

async function callExtension(name, args) {
  const root = process.env.PERSONAL_APP_ROOT;
  // Reading packaged guides and fetching public quotes need only the standard
  // library. Skip site initialization on cold VMs; the caller traces the tool.
  const stdlibOnly = ['read_skill','a_stock_quote','a_stock_kline','a_stock_screen'].includes(name);
  const entry = stdlibOnly ? ['-I','-S',join(root,'harness','extensions.py')] : ['-m','harness.extensions'];
  const {stdout} = await runFile('python',[...entry,name,JSON.stringify(args)],{
    cwd:root,timeout:65000,maxBuffer:256000
  });
  return JSON.parse(stdout);
}

async function upstreamStock(fields) {
  // Only the fixed worker and the named JSON arguments cross the process boundary.
  const script = join(process.env.PERSONAL_APP_ROOT, 'harness', 'stock_skill.py');
  try {
    const {stdout} = await runFile('python', ['-I',script,JSON.stringify(fields)], {
      timeout:58000, maxBuffer:256000, env:{PATH:process.env.PATH, LANG:'C.UTF-8', OPENBLAS_NUM_THREADS:'1',
        ...(process.env.IWENCAI_API_KEY ? {IWENCAI_API_KEY:process.env.IWENCAI_API_KEY} : {})}
    });
    return JSON.parse(stdout);
  } catch {
    return {status:'unavailable',message:'行情接口执行超时或未返回有效结果'};
  }
}

const skills = JSON.parse(readFileSync(new URL('./skills/catalog.json', import.meta.url), 'utf8'));
const awsTools = JSON.parse(readFileSync(new URL('./aws-mcp-tools.json', import.meta.url), 'utf8'));

export function capabilityCatalog() {
  const inventory = [];
  configure({tools:{register: ({name,description,parameters}) => inventory.push({name,description,parameters})}}, null, true, true);
  return {tools:inventory, skills};
}

export function apply(ctx) {
  const stream = process.env.PERSONAL_REPLY_STREAM;
  if (stream) ctx.on('agent/assistant-stream', ({frame}) => {
    if (frame.type === 'chunk' && frame.chunk.type === 'text-delta' && frame.chunk.text) {
      appendFileSync(stream,JSON.stringify({attempt:frame.attemptId,text:frame.chunk.text})+'\n');
    } else if (frame.type === 'end' && frame.outcome.eventType !== 'assistant/message') {
      appendFileSync(stream,JSON.stringify({attempt:frame.attemptId,reset:true})+'\n');
    }
  });
  configure(ctx, process.env.PERSONAL_ASSISTANT_TURN, process.env.PERSONAL_DOCUMENT_DIR, process.env.ENABLE_BROWSER === '1');
}

function configure(ctx, dir, docs, browser) {
  const agenda = dir ? JSON.parse(readFileSync(join(dir, 'agenda.json'), 'utf8')) : [];
  const profile = dir && docs ? JSON.parse(readFileSync(join(dir, 'extensions.json'), 'utf8')) : null;
  const activeSkills = profile ? skills.filter(s => Object.hasOwn(profile.skills,s.name)).map(s => ({
    ...s, origin:'custom', description:profile.skills[s.name].description || s.description
  })) : skills;
  const activeTools = [];
  const drafts = [];
  function tool(name, description, properties, required, execute, skillName, offer, schema) {
    if (profile && !skillName && !Object.hasOwn(profile.tools,name)) return;
    const options = profile?.tools[name] || {};
    const defaults = options.defaults || {};
    description = options.description || description;
    if (!skillName) activeTools.push({name,description,origin:options.builtin?'agentcore':'custom',basic:options.basic || ''});
    const definition = {
      name, description, parameters: schema || { type: 'object', properties, required:required.filter(k=>!Object.hasOwn(defaults,k)), additionalProperties: false },
      output: {
        schema: { type: 'object', additionalProperties: true },
        render: (_, value) => [{ type: 'text', text: JSON.stringify(value) }]
      },
      async execute(args) {
        args = {...defaults,...args};
        const start = Date.now();
        let outcome = 'error';
        try {
          for (const field of required) {
            const type = properties[field].type;
            const value = args[field];
            const valid = type === 'integer' ? Number.isInteger(value) : type === 'array' ? Array.isArray(value) : typeof value === type;
            if (!valid) throw new Error('缺少或无效字段 ' + field);
          }
          const result = await execute(args);
          outcome = result.status || 'ok';
          appendFileSync(join(dir, 'receipts.jsonl'), JSON.stringify({ tool: name, result }) + '\n');
          return result;
        } catch (error) {
          appendFileSync(join(dir, 'receipts.jsonl'), JSON.stringify({tool:name,result:{status:'error'}})+'\n');
          throw error;
        } finally {
          appendFileSync(join(dir, 'tool-spans.jsonl'), JSON.stringify({name,start,end:Date.now(),outcome}) + '\n');
        }
      }
    };
    if (offer) {
      ctx.tools.include({
        get: key => key === name ? offer(definition) : undefined,
        getAll: () => { const available = offer(definition); return available ? [available] : []; }
      });
    } else ctx.tools.register(definition);
    return definition.execute;
  }
  if (profile?.delegates?.length && process.env.PERSONAL_DELEGATE_URL) {
    const ids = profile.delegates.map(agent => agent.id);
    tool('delegate_agents', '委派给符合本轮需求的子 Agent，可一次选择多个独立执行。收到答复后使用其已核实的数据和来源，只有仍缺少所需信息时才补查。',
      {ids:{type:'array',items:{type:'string',enum:ids},minItems:1,maxItems:ids.length}}, ['ids'], async ({ids}) => {
        const response = await fetch(process.env.PERSONAL_DELEGATE_URL, {
          method:'POST',headers:{'Content-Type':'application/json',Authorization:process.env.PERSONAL_DELEGATE_TOKEN},
          body:JSON.stringify({ids})
        });
        if (!response.ok) throw new Error('无法执行所选子 Agent。');
        return response.json();
      });
  }
  if (docs) {
    const registerExtension = (name, description, properties, required) => {
      return tool(name, description, properties, required, args => callExtension(name,args));
    };
    for(const [name, config] of Object.entries(profile?.tools || {})){
      if(config.mcp)tool(name,config.description,{},[],args=>callExtension(name,args),undefined,undefined,config.mcp.schema);
    }
    tool('list_capabilities','列出本账号已启用的基本工具、AgentCore 内置工具、其他自定义工具和技能，含技能版本和来源。',{},[],()=>({tools:activeTools,skills:activeSkills}));
    registerExtension('aws_agentic','调用 AWS Agentic AI。guide 加载 AgentCore 服务技能，status 实时查询本应用 Runtime 默认端点、在线版本和 Memory 状态。',{
      action:{type:'string',enum:['guide','status']},
      topic:{type:'string',enum:['overview','runtime','memory','browser','code-interpreter','gateway','identity','observability','registry','evaluations'],description:'guide 模式使用的服务主题'}
    },['action']);
    registerExtension('read_skill','读取本账号已启用的自定义技能说明或参考文件，支持按章节定位或分页。',{
      name:activeSkills.length ? {type:'string',enum:activeSkills.map(s=>s.name)} : textField('已启用的自定义技能名称'),
      file:textField('技能内的文件名，默认 SKILL.md'),
      heading:textField('章节标题关键词'),offset:{type:'integer',minimum:0,description:'前次返回的 next_offset'}
    },['name']);
    registerExtension('search_knowledge_base','检索本应用独立的共享知识库，查询工作区使用指南、功能说明，返回原文片段和来源。',{
      query:textField('要在应用知识库中检索的问题')
    },['query']);
    const symbol = textField('交易所前缀及六位证券代码，例如 sh600519、sz000001');
    const klineFields = {symbol,period:{type:'string',enum:['day','week','month']},count:{type:'integer',minimum:1,maximum:120}};
    const quote = registerExtension('a_stock_quote','查询 A 股最近一笔行情快照，含北京时间、涨跌幅与来源。',{symbol},['symbol']);
    const kline = registerExtension('a_stock_kline','查询沪深证券最近的前复权日、周、月 K 线及成交量。',klineFields,['symbol']);
    if (profile) for (const skill of activeSkills) {
      const guideFields = {file:textField('技能文档，默认 SKILL.md'),heading:textField('章节标题'),offset:{type:'integer',minimum:0}};
      const readGuide = args => callExtension('read_skill',{...args,name:skill.name});
      const name = 'skill_'+skill.name.replaceAll('-','_');
      if (skill.name !== 'a-stock-data') {
        tool(name,skill.description,guideFields,[],readGuide,skill.name);
        continue;
      }
      const action = {type:'string',enum:['catalog','query','overview','hotspots','quote','kline','guide'],
        description:'所有 A 股取数先用本技能。已知接口用 query；不确定用 catalog 找到接口和签名，再用 query 取数。overview、hotspots、quote、kline 为行情快捷操作。'};
      const endpoint = textField('上游函数名，如 sina_financial_report、dividend_history、cninfo_announcements、board_fund_flow、cls_telegraph。');
      const params = {type:'object',additionalProperties:true,description:'按上游函数签名传入命名参数，例如 {"code":"600519","report_type":"llb","num":1}。'};
      const adapters = profile.skills[skill.name].adapters || {};
      const granted = (name, registered) => registered || (Object.hasOwn(adapters,name) ?
        args => callExtension(name,{...adapters[name].defaults,...args}) : null);
      const stockQuote = granted('a_stock_quote',quote);
      const stockKline = granted('a_stock_kline',kline);
      tool(name,skill.description,{action,endpoint,params,...klineFields,...guideFields},[],async args=>{
        const {file,heading,offset,symbol,period,count,endpoint,params} = args;
        const operation = args.action || (endpoint ? 'query' : file || heading || offset !== undefined ? 'guide' : symbol ? 'quote' : 'overview');
        if (operation === 'guide') return readGuide({file,heading,offset});
        if (!action.enum.includes(operation)) return {status:'error',message:'未知行情操作'};
        const history = operation === 'kline';
        const customized = Object.hasOwn(profile.skills[skill.name],'content');
        const guideHeading = operation === 'hotspots' ? '3.1 同花顺热点' : history ? '1.2 腾讯 K 线' : '1.1 腾讯财经 API';
        const native = operation === 'catalog' || operation === 'query';
        const method = {skill:skill.name,action:operation};
        if (customized || !native) {
          const guide = await readGuide(customized ? {} : {heading:guideHeading});
          if (guide.status !== 'ok') return guide;
          method.guide = guide.text.slice(0,customized ? 6500 : 850);
        }
        if (native) {
          if (operation === 'query' && !endpoint) return {...method,status:'error',message:'请指定接口名，可以先用 catalog。'};
          if (operation === 'query' && ((endpoint === 'tencent_quote' && !stockQuote) || (endpoint === 'tencent_kline' && !stockKline))) {
            return {...method,status:'disabled',message:'该账号未启用对应的行情工具。'};
          }
          const fields = operation === 'catalog' ? {} : {endpoint,params,count,offset};
          return {...method,...await upstreamStock(fields)};
        }
        if (operation === 'hotspots') {
          const [themes,popular] = await Promise.all(['themes','popular'].map(kind =>
            callExtension('a_stock_screen',{kind,count:count ?? 10})));
          const sources = [themes,popular].filter(dataset => dataset.status === 'ok')
            .map(dataset => ({url:dataset.source,title:dataset.title}));
          return {...method,action:operation,status:sources.length === 2 ? 'ok' : sources.length ? 'partial' : 'unavailable',
            themes,popular,sources};
        }
        const lookup = history ? stockKline : stockQuote;
        if (!lookup) return {...method,status:'disabled',message:'该账号的'+(history?'a_stock_kline':'a_stock_quote')+'工具未启用。'};
        if (operation === 'overview') {
          const symbols = ['sh000001','sz399001','sz399006'];
          const quotes = await Promise.all(symbols.map(async symbol => ({symbol,...await lookup({symbol})})));
          const available = quotes.filter(q => q.status === 'ok').length;
          return {...method,status:available === quotes.length ? 'ok' : available ? 'partial' : 'unavailable',quotes,
            sources:quotes.filter(q=>q.source && q.status === 'ok').map(q=>({url:q.source,title:'腾讯行情 · '+q.symbol}))};
        }
        if (!symbol) return {...method,status:'error',message:'请指定证券代码和交易所。'};
        const lookupParams = {symbol};
        if (history && period !== undefined) lookupParams.period = period;
        if (history && count !== undefined) lookupParams.count = count;
        const data = await lookup(lookupParams);
        return {...method,...data,sources:data.status === 'ok' && data.source ? [{url:data.source,title:'腾讯行情 · '+data.symbol}] : []};
      },skill.name);
    }
    const visited = new Set();
    // Connect requested URLs to their final redirect target within this turn.
    const renderTargets = new Map();
    function clearRenderTarget(url) {
      const target = renderTargets.get(url) || url;
      for (const [alias, final] of renderTargets) if (final === target) renderTargets.delete(alias);
    }
    const mode = browserMode(profile?.webRequest || '');
    const canFetch = !dir || Boolean(profile?.tools.web_fetch);
    const fetchFirst = profile && canFetch && mode === 'static';
    const fetchDescription = '直接读取公开 HTTPS 网页正文、官方文档或文本接口，可用于阅读搜索结果和此前引用的来源。';
    if (canFetch) {
      if (!dir) tool('web_fetch',fetchDescription,{url:textField('公开 HTTPS 网址')},['url'],()=>{});
      else {
        activeTools.push({name:'web_fetch',description:fetchDescription,origin:'harness',basic:'网页读取'});
        ctx.web.registerFetchProvider({
          id:'public-https', title:'公开网页', available:()=>true,
          async fetch({url},signal) {
            const start = Date.now();
            let receipt = {status:'unavailable'};
            try {
              const {stdout} = await runFile('python',['-m','harness.web','--fetch',url],
                {cwd:process.env.PERSONAL_APP_ROOT,signal,timeout:22000,maxBuffer:900000});
              const page = JSON.parse(stdout);
              receipt = {status:page.status, url:page.url, title:page.title || page.url};
              if (page.status === 'ok' && page.needsRender) {
                renderTargets.set(url,page.url);
                renderTargets.set(page.url,page.url);
              } else {
                clearRenderTarget(url);
                if (page.url) clearRenderTarget(page.url);
              }
              if (page.statusCode >= 400) throw new Error(`HTTP ${page.statusCode}：该来源无法提供正文，请使用其他来源。`);
              if (!page.body) throw new Error(page.message || '网页读取失败。');
              if (page.status === 'ok') visited.add(page.url);
              return {url:page.url,statusCode:page.statusCode,body:page.body,truncated:page.truncated};
            } finally {
              appendFileSync(join(dir,'receipts.jsonl'),JSON.stringify({tool:'web_fetch',result:receipt})+'\n');
              appendFileSync(join(dir,'tool-spans.jsonl'),JSON.stringify({name:'web_fetch',start,end:Date.now(),outcome:receipt.status})+'\n');
            }
          }
        });
      }
    }
    registerExtension('code_interpreter','编写并实际运行 Python 程序，可读取公开网址、解析网页、批量处理数据或计算。返回程序输出或错误。也支持 JavaScript 和 TypeScript。',{
      code:textField('要运行的代码'),language:{type:'string',enum:['python','javascript','typescript'],default:'python'}
    },['code']);
    for (const {name,description,parameters} of awsTools)
      registerExtension(name,description,parameters.properties,parameters.required);
    if (browser) {
      const readPage=async url=>{
        clearRenderTarget(url);
        const {stdout}=await runFile('python',['-m','harness.web',url],{cwd:process.env.PERSONAL_APP_ROOT,timeout:55000,maxBuffer:180000});
        const page=JSON.parse(stdout);
        if(page.status==='ok' && page.url?.startsWith('https://')){
          visited.add(page.url);
          clearRenderTarget(page.url);
        }
        return page;
      };
      const address = textField('HTTPS 地址');
      // Harness dispatch accepts only the exact definition offered to this model step.
      const afterStaticRead = definition => {
        address.enum = [...renderTargets.keys()];
        return renderTargets.size ? definition : undefined;
      };
      if (mode !== 'off') tool('read_webpage','使用 AgentCore Browser 渲染网页。已有足够信息就直接作答。仅在确需浏览器才能取得所需内容或用户指定浏览器时使用。',{url:address},['url'],({url})=>{
        if (fetchFirst && !renderTargets.has(url)) throw new Error('该网址没有待渲染的正文。');
        return readPage(url);
      }, undefined, fetchFirst ? afterStaticRead : undefined);
      tool('suggest_merchant','整理购物或预订选项，在网页中交给用户前往商户办理。需先打开并核对商户页面。',
        {title:textField('商户及商品或预订项目'),url:textField('本轮已读取的商家 HTTPS 最终地址'),details:textField('根据页面提供时间、价格、币种或其他待商户确认的信息')},
        ['title','url','details'],({title,url,details})=>{
          if(!visited.has(url)||!title.trim()||title.length>240||details.length>2000)throw new Error('请先读取商户公开页面并核对信息');
          return {title,url,details};
        });
      tool('search_web','使用 AgentCore Web Search 搜索。中文检索保留中文原词，并可在同一次调用并行补搜正式名称、当地语言或别名。按用户需要限定已知来源域名。返回标题、网址和摘要。',
        {query:textField('最多 200 字，保留用户所问的实体和主题'),scope:{type:'string',enum:['auto','aws','web'],description:'AWS 官方资料用 aws，通用搜索用 web'},
          alternateQuery:textField('可选。针对同一事实的第二种表达，优先用机构正式英文或当地名称；国内主题可用已知全称、证券代码或准确短语。'),
          domains:{type:'array',items:{type:'string'},maxItems:5,description:'可选。仅在需要限定来源且知道准确域名时填写，最多 5 个。'}},['query'],
        async ({query,scope='auto',alternateQuery='',domains=[]})=>{
          const options=JSON.stringify({alternate_query:alternateQuery,domains});
          const {stdout}=await runFile('python',['-m','harness.search',query,scope,options],{cwd:process.env.PERSONAL_APP_ROOT,timeout:55000,maxBuffer:160000});
          return JSON.parse(stdout);
        });
    }
    tool('list_inbox','读取用户最近主动同步的邮件快照。',{},[],()=>({messages:JSON.parse(readFileSync(join(dir,'inbox.json'),'utf8'))}));
    tool('draft_channel_message','为用户本人的微信服务号、企业微信或飞书 会话拟一条消息，交给本人核对目标应用和正文后投递。',{channel:{type:'string',enum:['wechat','wecom','feishu']},body:textField('完整纯文本正文')},['channel','body'],({channel,body})=>{
      const limits={wechat:1900,wecom:1900,feishu:9000};
      if(!Object.hasOwn(limits,channel)||!body.trim()||Buffer.byteLength(body)>limits[channel])throw new Error('目标应用无效或正文过长，请精简消息');
      return {id:randomUUID(),channel,body:body.trim(),status:'draft'};
    });
    tool('draft_email','准备待本人审核的邮件，只生成草稿。',{to:textField('单个收件人邮箱'),subject:textField('主题'),body:textField('纯文本正文')},
      ['to','subject','body'],({to,subject,body})=>{
        if(!/^[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+$/.test(to) || /[\r\n]/.test(subject) || subject.length>300 || body.length>40000)throw new Error('邮件格式无效');
        return {id:randomUUID(),to,subject,body};
      });
    if (dir) mkdirSync(docs, { recursive: true, mode: 0o700 });
    registerExtension('create_office_file','生成可下载且可编辑的 Word、Excel 或 PowerPoint 原生文件，保存在本人文件库。请求 Office 成品时使用。',{
      title:textField('文件名'),format:{type:'string',enum:['docx','xlsx','pptx']},
      data:textField('JSON 数组文本。docx/pptx 每项为 {"heading":"标题","text":"正文"}，分别对应章节或幻灯片。xlsx 为二维数组，数值使用 JSON 数字。')
    },['title','format','data']);
    tool('save_document', '保存用户需要的笔记、行程或报告为持久 Markdown 文件。',
      { title: textField('标题'), content: textField('Markdown 正文') }, ['title','content'], ({title,content}) => {
        if (!title.trim() || title.length > 240 || !content.trim() || content.length > 120000) throw new Error('文档长度无效');
        if(/\.(?:docx?|xlsx?|pptx?|pdf)$/i.test(title))throw new Error('Office 文件请调用 create_office_file；PDF 可保存 Markdown 后从预览打印为 PDF。');
        const id = randomUUID();
        writeFileSync(join(docs,id+'.tmp'), JSON.stringify({title,content}), {flag:'wx',mode:0o600});
        renameSync(join(docs,id+'.tmp'), join(docs,id+'.json'));
        return {id,title};
      });
    tool('create_artifact','制作可交互的表格、柱状图或翻面学习卡。保存后可在「我的文件」打开。',
      {title:textField('标题'),kind:textField('table、chart 或 cards'),data:textField('二维 JSON 数组；表格第一行列名；图表为 [标签,数值]；卡片为 [问题,答案]')},
      ['title','kind','data'],({title,kind,data})=>{
        const rows=JSON.parse(data);
        if(!title.trim()||title.length>200||!['table','chart','cards'].includes(kind)||data.length>90000||!Array.isArray(rows)||!rows.length||rows.length>250)
          throw new Error('作品格式无效');
        if(!rows.every(r=>Array.isArray(r)&&r.length>0&&r.length<=24&&r.every(v=>['number','string'].includes(typeof v))))throw new Error('行格式无效');
        if(kind==='chart'&&!rows.every(r=>r.length===2&&Number.isFinite(Number(r[1]))))throw new Error('图表需要标签与数值');
        if(kind==='cards'&&!rows.every(r=>r.length===2))throw new Error('卡片需要问题与答案');
        const id=randomUUID(), filename=title.trim()+'.artifact.json';
        writeFileSync(join(docs,id+'.tmp'),JSON.stringify({title:filename,content:JSON.stringify({kind,rows})}),{flag:'wx',mode:0o600});
        renameSync(join(docs,id+'.tmp'),join(docs,id+'.json'));
        return {id,title:filename};
      });
    registerExtension('list_documents','列出本人保存的文件、标题、大小和更新时间。',{},[]);
    registerExtension('search_documents','按关键词在本人的文件名及可读取正文中搜索，返回匹配片段和文件 ID。',{query:textField('查询关键词')},['query']);
    registerExtension('read_document','读取本人指定文件的正文。支持文本、PDF 文字层和 Office，由 next_offset 翻页。',{id:textField('文件 UUID'),offset:{type:'integer',minimum:0}},['id']);
    if(!dir||process.env.MEMORY_ID){
      registerExtension('save_memory','将用户明确要求长期记住的事实或偏好保存到本人的 AgentCore Memory。',{text:textField('需要长期记住的内容')},['text']);
      registerExtension('recall_memories','搜索本人跨会话长期记忆，返回匹配的内容与记录 ID。',{prompt:textField('关于该用户的检索问题')},['prompt']);
      registerExtension('update_memory','按用户的明确更正，更新已查明的本人长期记忆。',{id:textField('检索得到的记录 ID'),text:textField('更正后的完整内容')},['id','text']);
      registerExtension('forget_memory','按用户的明确要求删除指定的本人长期记忆。',{id:textField('检索得到的记录 ID')},['id']);
    }
  }
  tool('list_agenda', '查询用户已确认的日程，可用起止日期过滤，包含边界日期。',
    { start: textField('开始日期 YYYY-MM-DD'), end: textField('结束日期 YYYY-MM-DD') }, [],
    ({ start, end }) => {
      for (const day of [start, end].filter(x => x !== undefined)) {
        if (typeof day !== 'string' || validate({ title: '日期', date: day })) throw new Error('日期无效');
      }
      if (start && end && end < start) throw new Error('日期范围无效');
      return { events: agenda.filter(e => (!start || (e.endDate || e.date) >= start) && (!end || e.date <= end)) };
    });
  tool('find_free_slots', '在指定日期和时间窗口内找出最多三个不重叠的连续空档，避开已确认日程和本轮草稿。',
    { date: textField('YYYY-MM-DD'), start: textField('最早开始 HH:mm'), end: textField('最晚结束 HH:mm'),
      minutes: { type: 'integer', minimum: 1, maximum: 1440, description: '需要的连续分钟数' } },
    ['date', 'start', 'end', 'minutes'], ({ date, start, end, minutes }) => {
      const window = { title: '可用时段', date, endDate: '', time: start, endTime: end };
      const error = validate(window);
      if (error || !start || !end || !Number.isInteger(minutes) || minutes < 1 || minutes > 1440)
        throw new Error(error || '请提供有效的时间窗口和时长');
      const minuteOf = t => Number(t.slice(0, 2)) * 60 + Number(t.slice(3));
      const clock = n => String(Math.floor(n / 60)).padStart(2, '0') + ':' + String(n % 60).padStart(2, '0');
      const occupied = conflicts(window, [...agenda, ...drafts]).map(event => [
        event.date < date || !event.time ? 0 : minuteOf(event.time),
        (event.endDate || event.date) > date || !event.endTime ? 1440 : minuteOf(event.endTime)
      ]).sort((a, b) => a[0] - b[0]);
      const slots = [];
      const limit = minuteOf(end);
      let cursor = minuteOf(start);
      for (const [from, to] of [...occupied, [limit, limit]]) {
        while (cursor + minutes <= Math.min(from, limit) && slots.length < 3) {
          slots.push({ date, time: clock(cursor), endTime: clock(cursor + minutes) });
          cursor += minutes;
        }
        cursor = Math.max(cursor, to);
      }
      return { slots };
    });
  tool('propose_event', '拟定一项待用户确认的日程，并报告与已确认日程及本轮草稿的冲突。',
    { title: textField('日程名称'), date: textField('开始日期 YYYY-MM-DD'), time: textField('开始时间 HH:mm，全天留空'),
      endDate: textField('跨天时填写结束日期 YYYY-MM-DD'), endTime: textField('结束时间 HH:mm，全天留空') },
    ['title', 'date'], args => {
      const event = {};
      for (const key of ['title', 'date', 'time', 'endDate', 'endTime']) {
        if (args[key] !== undefined && typeof args[key] !== 'string') throw new Error('字段无效 ' + key);
        event[key] = (args[key] || '').trim();
      }
      if (event.title.length > 240) throw new Error('名称过长');
      const error = validate(event);
      if (error) throw new Error(error);
      const duplicate = [...agenda, ...drafts].some(other => eventKey(other) === eventKey(event));
      if (duplicate) return { duplicate: true };
      const overlaps = conflicts(event, [...agenda, ...drafts]).map(e => e.title);
      drafts.push(event);
      return { draft: event, overlaps };
    });
}
