# PersonalAgent · 个人助理

PersonalAgent 是可部署在自己 AWS 账号中的中文个人助理。用户可以在网页或 Android 上继续对话，让助理查资料、处理文件、整理邮件和跟进日程。每个账号独立保存会话、文件和长期记忆。

[打开工作区](https://agent.zhangwangshu.com/) · [下载 Android 客户端](https://agent.zhangwangshu.com/android/personal-assistant-1.1.0.apk) · [Android 构建说明](android/README.md)

## 实现

- **客户端**采用 Vite 和 JavaScript。Android 通过 WebView 打开同一工作区，支持从系统分享菜单发送文字和链接，以及选择和保存文件。登录页和侧栏可检查客户端更新。[网页代码](frontend/) · [共用模块](shared/)
- **后端**采用 Python，在 ECS Fargate 上处理 Cognito 登录、任务队列、邮件和消息回调。对话通过 SSE 实时显示正文和工具进度，客户端刷新后可以重新连接正在执行的任务。[后端代码](backend/)
- **助理**在 AgentCore Runtime 内运行 DeepSeek Harness，由 Harness 恢复会话并调度工具，默认调用 Amazon Bedrock 上的 GPT-6.2 Sol。OpenTelemetry 将模型和工具调用追踪发送到 CloudWatch。[助理代码](harness/)

在仓库根目录运行 `npm ci` 安装前端依赖。`npm run dev` 启动开发服务器，`npm test` 运行前端测试，`npm run build` 生成 `dist/index.html`。

## 架构

[![PersonalAgent 的 AWS 架构。CloudFront 分发前端，ECS 调用 AgentCore Runtime，RDS、EFS 和 AgentCore Memory 分别保存业务数据、文件和长期记忆。](docs/architecture/personal-agent.png)](docs/architecture/personal-agent.svg)

CloudFront 通过 OAC 读取私有 S3 中的前端资源。普通 API 请求经 API Gateway HTTP API 到达 ECS，实时对话通过启用响应流式传输的 REST API。两条路径共用 VPC Link 和内网 ALB。后台任务由 EventBridge Scheduler 调用 VPC 内的 Lambda，Lambda 通过 RDS 领取任务并调用 AgentCore Runtime。RDS for PostgreSQL 保存账号、会话索引和任务状态。Runtime 将 EFS 挂载到 `/mnt/personal`，保存个人文件及 Harness 会话历史。AgentCore Memory 按账号提取和检索长期记忆。部署脚本创建使用 PUBLIC 网络的 AgentCore Code Interpreter，Runtime 通过 `CODE_INTERPRETER_ID` 选择它来读取公开数据并运行代码。

Cognito 验证登录凭据，RDS 保存账号 ID 与 Cognito `sub` 的映射。ECS 和后台 Lambda 使用各自的 AgentCore 工作负载身份，通过 AgentCore Identity 获取 Cognito 服务访问令牌。Runtime 校验令牌所属的 Cognito 客户端和调用权限。

## 功能

- 新建、继续或删除**历史会话**，查看执行进度。在会话顶部可切换当前区域的 Bedrock 对话模型，已有上下文会随会话继续。助理自动从对话中提取偏好、事实和情节，用户可以查看、更正或删除这些记忆。
- 在**项目空间**保存固定指令和参考资料，检索 PDF 和 Office 文档，生成 Word、Excel 和 PowerPoint 文件。
- 在「工具与技能 → 内置工具」逐项启用或停用主 Agent 的五个内置工具。默认全部开启，修改从下一轮对话生效。子 Agent 的工具在「我的 Agent」中单独授权。
- 主助理和子 Agent 可直接解释稳定概念，资料足够时即可回答。优先用匹配的技能与 API，需要发现来源时用 Web Search。中文查询可同时补搜正式名称或别名，并可限定官网域名。有网址时用 Web Fetch 读正文。需要程序化提取、批量处理或计算时，助理编写 Python 并在 AgentCore Code Interpreter 中运行，根据输出作答。需要渲染网页或用户指定浏览器时才使用 Browser。
- 通过 AgentCore Gateway 检索 Bedrock 共享知识库。按账号管理 A 股行情、AWS MCP 等工具与技能。例如，A 股财报走 a-stock-data 的数据接口，AWS Context 用法先查已启用的 aws-context 技能指南。
- 安排日程和后台任务。单次、每天、每周和新邮件检查由 EventBridge Scheduler 触发，也可立即在后台运行。执行页显示进度，结果保存在活动记录，完成或失败时推送个人通知，可读历史并标记已读。通过每日晨报跟进邮件与目标。支持网易 163、QQ、Hotmail、Outlook 等邮箱，也可通过微信服务号、企业微信或飞书与助理私聊。
- 在「应用连接」添加账号专属的 HTTPS Streamable HTTP MCP 服务，可逐个填写或粘贴 `mcpServers` / `servers` JSON 批量导入，支持可选的 Bearer Token。连接后逐项授权工具，也可刷新工具、暂停或移除连接。选用这些工具的子 Agent 仍需单独授权。

在「我的 Agent」写一句话、选择已有文档或上传文档，即可生成子 Agent 的名字和职责。工具、技能和运行时可读文件按需勾选。主助理会按职责自动委派。要点名时，在对话框输入 `@`，按名称筛选并选择当前账号的子 Agent。主助理和子 Agent 在同一 AgentCore Runtime 调用中执行。每个子任务从空白 Harness 会话开始，接收本轮问题和获准的资料。对话中可查看各子任务的进度、答复和来源。

## 使用

1. 登录工作区，在「助理对话」中添加文件，试试“总结这份报告，列出三个结论，并保存为 Word”。从「我的文件」下载结果，从「历史」继续追问。
2. 在「邮箱与审批」连接个人邮箱。网易 163 使用开启 IMAP/SMTP 后生成的客户端授权码。同步后可请助理整理邮件，核对草稿并确认发送。
3. 要使用飞书或微信，由管理员在「应用连接」配置对应渠道。用户生成自己的连接码，在机器人或服务号私聊中发送 `连接 <连接码>` 即可绑定。

## 部署

部署脚本通过 boto3 直接调用 AWS API。准备 Python 3.10+、Node.js 22.12+、支持 `linux/arm64` 的 Docker Buildx 和 AWS 凭据。在同一 VPC 的两个可用区各选一个具备出站网络的私有子网，将 `VPC_ID`、`SUBNET_A`、`SUBNET_B` 设为对应 ID。[部署脚本](deploy/aws.py)

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt

python deploy/aws.py --region us-east-1 --vpc-id "$VPC_ID" --private-tasks \
  --task-subnets "$SUBNET_A" "$SUBNET_B" --runtime-subnets "$SUBNET_A" "$SUBNET_B" \
  --alb-subnets "$SUBNET_A" "$SUBNET_B"
```

行情接口的 Python 依赖由 Runtime 镜像安装。本地运行行情技能或 Harness 测试时，请使用 Python 3.12 并额外执行 `python -m pip install -r harness/stock-requirements.txt`。

上面的命令预览部署目标。核对后在同一条命令末尾加上 `--apply` 即可部署或更新。完成后打开脚本输出的工作区地址，从部署区域的 Secrets Manager 读取初始管理员凭据（默认名称 `personal-dsh/owner`），登录「账号管理」创建用户。

Cognito 用户池关闭自助注册。已有账号首次使用原密码登录时，由迁移 Lambda 校验旧凭据并关联 Cognito 账号。迁移沿用原 RDS 账号 ID，因此历史会话、文件、记忆和计划任务归属保持一致。
