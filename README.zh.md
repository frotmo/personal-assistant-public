[English](README.md) | 简体中文

# Assistant — 轻量常驻个人助手

工作流为骨架、LLM 为大脑：确定性代码负责可靠性关键路径（收信去重、索引、审批锁、发送），
LLM 只负责判断类节点（分类、检索推理、拟稿）。

## 架构

```
core/      领域核心：任务状态机、审批门、调度器、事件总线、协助认证接口
           只定义接口，不 import 具体适配器
kb/        Markdown 知识库读写、SQLite FTS5 增量索引、带出处检索
mail/      IMAP 同步、双重去重、线程重建、草稿、outbox（哈希锁定发送）
portal/    校园门户客户端（SSO OAuth + VPN，纯 HTTP 会话；站点差异私有配置）
channels/  feishu（lark-oapi 长连接 + 审批卡片）、web（FastAPI 移动面板）
llm/       OpenAI 兼容客户端 + 工具循环（第一版 deepseek-flash）
flows/     跨工具流程：声明式 YAML，副作用节点自动挂审批门
data/      运行时数据（git 忽略）：assistant.db、kb/、tasks/、drafts/
scripts/   部署与侦察脚本
```

依赖方向：`channels / mail / portal / flows → core ← kb / llm`。
读源码建议从 `core/` 的接口定义入手。

## 硬保证（代码级，不靠提示词）

- 邮件去重：UIDVALIDITY+UID 与 Message-ID 双键落库，重启不重复处理
- 发送/提交：审批时 SHA-256 锁定内容，只执行与确认哈希一致的版本
- 登录态过期：挂起对应数据源 + 飞书通知 + 一次性协助登录链接；密码/二次验证码不落盘
- 一切外发副作用必经审批门

## 配置

复制 `config.example.yaml` 为 `config.yaml`（git 忽略）。
所有 secret 走环境变量，config 中只写环境变量名。

门户域名、表单字段与业务接口路径放在 `portal/site.local.yaml`（git 忽略）。
从 `portal/site.example.yaml` 复制后填写自己的站点档案；示例只含占位符。

## 部署目标

Ubuntu 24.04 VPS（4C4G），单进程 asyncio + systemd，SQLite 单文件存储，
知识库与任务归档 git 版本化。