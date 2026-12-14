# 个人助理

生产工作区使用 [agent.zhangwangshu.com](https://agent.zhangwangshu.com/)。

Android 8.0 及以上可安装签名 APK，使用同一工作区账号。支持从 Android 分享菜单接收文字和链接、从系统文件选择器添加附件、将助手生成的文件保存到手机。[下载 Android 客户端](https://agent.zhangwangshu.com/android/personal-assistant-1.0.1.apk) · [Android 构建说明](android/README.md)


浏览器端可以通过中文对话安排日程、整理邮件、查阅公开网页、写文档和设置后台任务。AWS 端使用官方 DeepSeek Harness 运行时。网页中“提取日程”也支持离线使用。

## 线上架构

```text
CloudFront ── OAC ── 私有 S3（前端）
     └── /api/* ── HTTPS API Gateway ── VPC Link ── 内网 ALB ── ECS Fargate
                                                               ├── 私有 RDS PostgreSQL
                                                               └── AgentCore Runtime（DeepSeek Harness）
                                                                    ├── 原生 EFS Access Point 挂载
                                                                    ├── AgentCore Memory
                                                                    ├── AgentCore Browser / Code Interpreter / Web Search
                                                                    ├── AgentCore Gateway → Bedrock Managed Knowledge Base → 应用专属 S3 资料源
                                                                    └── Bedrock 或配置的模型提供方
```

账号、加盐密码哈希、可撤销的登录会话、日程、任务队列、邮件草稿和活动记录保存在 RDS。账号标识由 ECS 从登录会话解析，客户端提交的 actor 不参与授权。登录 Cookie 采用 Secure、HttpOnly、SameSite=Strict 和 7 天有效期。管理员可以打开「账号管理」创建其他账号。

ECS 使用 RDS 短暂排队传递文件，任务结束时清除上传内容，下载结果供客户端重试约 15 分钟后清理。文件长期保存在 EFS。

EFS 加密文件系统通过 AgentCore Runtime 的 `filesystemConfigurations.efsAccessPoint` 挂载到 `/mnt/personal`。个人文档按账号分目录，Harness 会话文件按账号和会话分目录。上传、下载、读取和删除均在当前账号目录内完成。单文件上限 20 MiB。大文件分片上传，按 SHA-256 核对完整性，下载保留原始字节。可搜索文件名和提取的正文；支持常见文本、带文字层的 PDF，以及 DOCX、XLSX、PPTX。助理与网页均可读取旧版已上传的 Office 文件。扫描件需要 OCR，当前可保留和下载原件。正文预览最多 18 万字，PDF 最多提取前 80 页。对话可生成原生 Word、Excel 和 PowerPoint 文件。生成结果可以从本轮回复或历史对话直接打开和下载。Markdown 报告、CSV 表格和交互作品可预览或打印为 PDF。

AgentCore Memory 保存对话事件 30 天，并从普通对话自动提取偏好（USER_PREFERENCE）、事实（SEMANTIC）和情节（EPISODIC）。三种策略按账号隔离。事件携带真实会话 ID，策略保留该元数据时，可从「个人记忆」打开来源会话。每轮对话检索三类记忆。手动补充和更正仍可用，EFS 中的临时写入回执用于弥补索引延迟。自动提取在后台进行，情节通常在一次事件结束后出现。

## 使用

1. 打开 CloudFront 地址，输入账号和密码。初始管理员凭据位于当前 AWS 账户、部署区域的 Secrets Manager，默认密钥名为 `personal-dsh/owner`，内容含 `username` 和 `password`。管理员可给每位使用者创建独立账号。
2. 试试“明天上午九点到十一点找半小时做复盘”。助理查询已确认的日程并拟定草稿，核对后加入日历。日历可导出为带提醒的 `.ics`。
3. 试试“阅读 https://example.org/，把摘要保存成文档”。网页由 AWS 托管浏览器读取，文档保存在 EFS。打开“我的文件”即可下载。在“活动记录”能查看调用过的任务及其结果，继续对应的会话。
4. 在“后台任务”设定执行时间和频率。ECS 会在网页关闭后继续安排执行；结果记录在“活动记录”。涉及日程的草稿仍需确认。连接邮箱后可勾选执行前同步邮件，或通过邮件接收任务结果。
5. 在“邮箱与审批”连接 QQ 邮箱、网易 163 / 126 / Yeah 邮箱、腾讯企业邮箱、Foxmail、Yahoo、AOL、Gmail 或 iCloud Mail，使用服务商签发的客户端授权码或应用专用密码。连接凭据存入账号专属 Secrets Manager secret。点击同步读取最近 8 封邮件，助理可基于该快照拟定回信。检查收件人、主题及正文后，点击“确认发送这封邮件”才会提交 SMTP。iCloud 用户也可选择自己的远程日历，导入未来 30 天的事件供核对，并显式确认写入已保存的日程。在“邮箱与审批”可断开连接。请根据邮箱服务商要求启用 IMAP 和应用专用密码。

6. 在“目标与计划”录入目标和步骤，勾选已完成的步骤，点击“请助理给出下一步建议”。建议保存在目标卡片中。“定期跟进”可以为目标安排周期任务。选择“收到新邮件时”会每 5 分钟检查已连邮箱，建立基线后，有新邮件才调用助理。页面关闭后任务仍会执行。
7. 可以让助理“用翻面卡片制作十句旅行英语”或“把我的预算做成可筛选的表格”。作品在“我的文件”打开。支持语音识别的浏览器显示语音输入按钮，识别后的文字可编辑后发送。支持系统语音合成的浏览器可朗读回复。
8. 比价或预订调研可要求助理打开公开商户页面，核对并列出选项。用户在商户页面完成预订和支付。应用没有支付授权或代下单接口。

### Hotmail 和 Outlook.com

管理员在「邮箱与审批 → Microsoft 登录配置」登记本应用的 Microsoft Entra 公共客户端 ID，启用个人 Microsoft 账号、设备代码流程及委托权限 User.Read、Mail.Read、Mail.Send。用户在邮箱列表选择 Hotmail / Outlook.com / Live，打开微软登录页输入显示的代码并授权。应用通过 Graph 同步邮件；确认发件后调用 Graph sendMail。刷新令牌存入账号专属 Secrets Manager。每个账号可连接一个邮箱，切换会清除上个邮箱的快照。[Microsoft 设备登录流程](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-device-code) · [Graph 邮件接口](https://learn.microsoft.com/en-us/graph/api/user-list-messages)

### 工作台

桌面使用侧栏切换对话、日程、个人文件及应用连接，手机使用左上角导航。按 Ctrl K（macOS 使用 ⌘ K）可查找页面、渠道、工具和技能。聊天输入框支持 Ctrl Enter 或 ⌘ Enter 发送，Enter 用于换行。「助理对话」按账号显示可搜索、可改名的历史会话。聊天框里的「添加文件」将附件保存到个人文件，可在当轮提问并从历史消息重新打开。每个会话分页读取完整记录，点「新会话」即可另开话题。网页和已绑定通信应用的对话均可从这里继续。 网页和 Android 的聊天气泡会显示排队、记忆检索、分析步数、实际调用的工具和已用时间。临时断网后，客户端重连并继续查询原任务。刷新页面后可在原会话看进度和最终答复。周历可按日筛选，点击「全部日程」可恢复完整列表。

### 微信服务号、企业微信和飞书

管理员在「应用连接」展开对应平台的配置，复制页面显示的 HTTPS 回调地址，在平台控制台配置同一组凭据。表单中的凭据写入本部署的 AWS Secrets Manager，修改配置时需重新输入完整字段。每位用户登录后生成十分钟有效的连接码，向对应应用私聊发送 `连接 <连接码>`，刷新页面确认绑定，再发送需要助理处理的文字。点击「解除绑定」可停止后续投递。微信入口使用服务号会话。

| 平台 | 平台端设置 | 凭据 | 回调路径 |
|---|---|---|---|
| 微信服务号 | 启用消息与事件推送，选择 XML 安全模式，为具备客服消息权限的服务号配置出口 IP 白名单 | AppID、AppSecret、Token、EncodingAESKey | `/api/wechat/webhook` |
| 企业微信 | 在自建应用启用接收消息，设置应用可见范围和企业可信 IP | 企业 ID、AgentId、应用 Secret、Token、EncodingAESKey | `/api/wecom/webhook` |
| 飞书 | 启用企业自建机器人的单聊能力，开启事件加密，订阅 `im.message.receive_v1`，申请单聊消息读取及以机器人身份发消息权限，发布应用 | App ID、App Secret、Verification Token、Encrypt Key | `/api/feishu/webhook` |

收到消息后，ECS 校验签名与加密内容，将已绑定身份的文本按消息 ID 去重并写入 RDS 任务队列。助理回复原会话的发送方，完整内容和待确认草稿可在网页活动记录查看。微信客服消息遵循平台的回复时间和额度限制。投递前再次核对绑定；投递中断或结果不明确时，在活动记录提示用户。配置字段齐全后显示「可绑定」，完成私聊绑定后显示「已绑定」。官方说明见 [微信事件推送](https://developers.weixin.qq.com/doc/service/guide/dev/push/)、[微信客服消息](https://developers.weixin.qq.com/doc/service/guide/product/kf/intro.html)、[企业微信接收消息](https://developer.work.weixin.qq.com/document/path/90930) 和 [飞书消息 API](https://open.feishu.cn/document/server-docs/im-v1/message/create)。

## 部署与更新

生产域名在阿里云权威 DNS 中以 CNAME 指向 `drxf61w7bzc67.cloudfront.net`。CloudFront 使用 us-east-1 已签发的通配证书 `*.zhangwangshu.com`。部署参数 `--domain agent.zhangwangshu.com` 会为分配匹配现有证书并保留别名。登录 Cookie 按主机隔离，首次切换域名时使用原账号登录。

部署入口 [deploy/aws.py](deploy/aws.py) 使用 boto3 直接调用 AWS 服务。需要 Python 3.10+、Node.js 22.12+、AWS 凭据、Docker Buildx，及目标 VPC 内两个有出站网络的可用区子网。部署会使用一个独立 PostgreSQL 实例、EFS、ECS 服务、内网 ALB、AgentCore、托管知识库、应用专用 Gateway 接口端点和网络入口，这些资源会持续计费。更改应用前缀会创建另一套应用。

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python deploy/aws.py --region us-east-1
python deploy/aws.py --region us-east-1 --apply \
  --private-tasks --task-subnets SUBNET_A SUBNET_B \
  --runtime-subnets SUBNET_A SUBNET_B --alb-subnets SUBNET_A SUBNET_B
```

在本次部署的默认 VPC 中，`SUBNET_A`、`SUBNET_B` 分别是 `subnet-0a2862b27ad975452`、`subnet-0a4224066f26050c9`。Runtime 和 EFS 使用同一组可用区。部署使用两个有 NAT 的私有子网运行 Fargate，任务没有公网 IP。仅 ALB 可访问任务服务端口。对应选项为 `--private-tasks --task-subnets SUBNET_A SUBNET_B`。RDS 禁用公网访问，仅允许任务安全组连接。独立迁移任务启动数据库，正常 ECS 应用使用专属低权限数据库角色。

默认模型为 Amazon Bedrock 的 GPT-6.2 Astra，使用美国跨区域推理配置 `us.openai.gpt-6.2-astra`。Runtime IAM 角色授权调用 Bedrock ConverseStream；网页回复与活动记录显示实际模型及已打开的来源。DeepSeek Harness 负责会话和工具调用。已有 DeepSeek 官方或 Messages 兼容服务时，使用 `--provider NAME --model MODEL --model-url URL`。首次创建对应 AgentCore Identity Provider 时，可在部署环境设置 `DEEPSEEK_API_KEY`。

## 工具与技能

登录后打开「工具与技能 → 基本工具」可管理默认启用的 10 项工具。文件工具支持列出、搜索、阅读、保存文档，以及生成 Office 文档和交互作品。记忆工具支持保存、检索、更正和删除长期记忆。新账号可直接在对话中使用；已有账号按同一默认值启用，并保留曾经停用、卸载或编辑的选择。每项基本工具均可单独管理。AgentCore Memory 还会从日常对话自动提取偏好、事实和情节。

「AgentCore 内置」包含 Browser、Code Interpreter、Web Search 和通过 AgentCore Gateway 原生连接器访问的 Bedrock Managed Knowledge Base。知识库索引本应用独立 S3 数据源中的共享使用指南，用户私人文件保存在各自的 EFS 工作区。其他自定义工具和技能按账号安装。可编辑工具描述、默认入参及技能的 SKILL.md，也可停用、卸载、重新安装或恢复原版。Runtime 镜像提供技能分发模板，账号设置保存在 EFS 的 `/mnt/personal/<账号 UUID>/extensions.json`。每轮对话按当前配置注册工具与技能，包括已有会话和后台任务。

AWS 产品查询优先使用官方 AWS MCP Server。Runtime 使用自身 IAM 身份通过 SigV4 建立 MCP 会话，向助理开放文档搜索、文档阅读、区域列表、区域可用性和技能读取。扩展目录中的 `aws-context` 与 `amazon-bedrock` 来自 AWS Agent Toolkit。可安装的 `a-stock-data` 版本为 3.10.5，`read_skill` 可以按章节或偏移读取完整指南。启用技能后，问“看 A 股行情”会调用 `skill_a_stock_data`，读取本人账号的指南并通过 `a_stock_quote` 取上证指数、深证成指和创业板指的快照。问个股可查报价，问沪深日、周或月 K 线可通过 `a_stock_kline` 取最近 1 至 120 根。安装技能时会带上这两项行情工具，各账号单独停用或卸载的工具会保留其设置。股票代码带交易所前缀，例如 `sh600519`。休市期间的行情会带上数据源最后更新时间。

在「工具与技能」中启用 `aws_agentic` 工具及 `aws-agentic-ai` 技能后，可在对话里说“调用 AWS Agentic，查看本应用的在线版本和 Memory 状态”。`aws_agentic` 的 `status` 操作使用部署角色查询本应用的 DEFAULT 端点和 Memory 配置。`guide` 操作读取 AWS Samples 的对应服务指南，可通过 AWS MCP 查阅最新官方文档。[技能源版本](https://github.com/aws-samples/sample-agent-skills-for-builders/tree/b4d559561c2d602db544f46dc5c4226998e0078b/skills/aws-agentic-ai)

### 邮件与消息工作流

对话中的「同步并整理邮件」读取已连接邮箱最近 8 封邮件，助理按事项与期限整理。在「邮箱与审批」可展开单封邮件并起草回复。网页和已绑定的通信应用都能让助理使用本人最近同步的收件箱快照。

例如，说“把这份摘要发到我自己的飞书”。助理使用 `draft_channel_message` 拟定正文，用户在「邮箱与审批」核对目标应用和完整正文。点击确认后才会向本人绑定的微信服务号、企业微信或飞书 会话投递，页面可刷新查看平台回执状态。收件人邮箱在邮件草稿中单独核对。

## AgentCore 可观测性

Runtime 通过 AWS Distro for OpenTelemetry 启动 Python 进程，向 CloudWatch 导出会话、模型调用和工具执行 span。模型 span 包含输入和输出 token 数，工具 span 包含工具名、时长和结果状态。应用生成的 span 不写入提示词、工具参数和执行结果。ECS 把 W3C traceparent 传给 Runtime，并记录同一条追踪的入口 span。部署同时配置 Runtime 和 Memory 的服务端追踪投递。前往部署区域的 CloudWatch GenAI Observability 查看会话，或用 Logs Insights 在 `aws/spans` 和 Runtime 专属日志组中搜索会话编号，再用返回的 traceId 查找整条链路。

```sql
fields @timestamp, name, traceId, spanId, parentSpanId
| filter attributes.`session.id` = "替换为会话 UUID"
| sort @timestamp asc
```

ECS 依据 Runtime 版本选择运行实例，登录用户的会话历史从同一 EFS 路径恢复。

## 验证

`npm ci && npm test && npm run build` 检查日程逻辑并生成单文件前端。`.venv/bin/python -m unittest harness.test_runtime harness.test_search_model harness.test_extensions harness.test_library harness.test_registry` 验证真实 Harness 的工具调用和会话恢复，也覆盖空搜索、官方文档备用检索和 Bedrock 工具流转译。离线体验可以直接在 Chromium 中打开 [dist/index.html](dist/index.html)。

渠道与邮箱协议回归使用 `python -m unittest backend.test_channels backend.test_mail`，需要后端 Dockerfile 中的依赖。将 `CHAT_TEST_DATABASE` 设为本地测试 PostgreSQL 的连接串，再运行 `python -m unittest backend.test_conversations`，可验证历史分页、旧记录恢复、账号隔离和消息投递确认。

## Muse 调研

截至 2026-12-13，查阅 Muse 官网、技术说明以及 Meta 相关 GitHub 组织的公开仓库，未找到 Meta 发布的完整 Muse 个人助手源码。GitHub 上的 facebookresearch/MUSE 是一个多语言词向量项目。[Muse 官网](https://muse.ai/) · [同名研究仓库](https://github.com/facebookresearch/MUSE)

| Muse 功能 | 官方公开的工作方式 |
|---|---|
| 持续跟进目标 | 长期记忆跨会话保留，用户可查看、修改或删除。助手可以在事件触发或定时任务中继续处理目标，有新情况时再通知用户。[产品设计](https://muse.ai/blog/how-we-designed-muse) |
| 执行任务 | 每个用户有一台持久化的隔离虚拟机，助手可使用浏览器和文件系统。官方案例包括从学校邮件中发现日期、整理家庭日历和准备采购清单。[产品设计](https://muse.ai/blog/how-we-designed-muse) |
| 权限与确认 | 用户为不同连接器设定权限。Muse 提出外部操作，独立的 Sentinel 检查授权，必要时向用户确认。用户可检查行动记录。[权限设计](https://muse.ai/security-and-privacy) |

### 与 Muse、Manus 和 Today.ai 对应的工作流

| 产品 | 本应用已实现的工作流 |
|---|---|
| Manus | 「项目空间」保存固定指令及最多八份资料，支持项目会话、历史版本和恢复。回复引用来源编号与行号，来源卡片可打开当时版本的摘录。每份资料保存前 16000 字，单次向模型提供最多 6500 字符的带行号摘录。[Projects](https://manus.im/docs/features/projects) |
| Muse | 自动记忆支持来源会话、同类偏好核对与更正。「目标与计划」按步骤保存成果和会话，失败后重试当前步骤，核对后勾选完成并继续下一步。外发草稿另行确认。[产品设计](https://muse.ai/blog/how-we-designed-muse) |
| Today.ai | 「每日晨报」汇总本地日期的日程、已同步邮件和目标的下一步；能按日程标题关联邮件。支持定时、免打扰、推迟和关闭。后台生成，在线工作区提示新晨报，展示最近七份供翻阅。[Today.ai](https://today.ai/) |

### 可复用的开源项目

| 项目 | 适合复用的部分 | 许可 |
|---|---|---|
| OpenClaw | 个人助手运行时，已有消息渠道、技能和定时任务，适合接入聊天应用后逐步增加个人工作流。[仓库](https://github.com/openclaw/openclaw) | MIT |
| Suparagent | 自托管的智能体工作台，集中管理对话、记忆、例行任务和审批，可配置独立的执行环境。项目说明要求自备模型或引擎。[仓库](https://github.com/Anil-matcha/suparagent) | Apache-2.0 |
| OpenMousse | 自托管个人助手间的协作，官方示例是双方代理协商会议时间，由本人确认后定下安排。[仓库](https://github.com/openmousse/openmousse) | AGPL-3.0 |


