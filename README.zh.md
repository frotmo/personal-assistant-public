[English](README.md) | 简体中文

# Assistant — 轻量常驻个人助手

> **说明：本仓库为脱敏公开快照。** 本仓库是私有自部署个人助手的删减/脱敏副本：
> 真实门户域名、表单字段与业务接口路径、真实邮箱与飞书账号及会话 ID、服务器地址、
> 凭证、知识库数据，以及仅存在于部署环境的运维脚本均已移除或替换为占位符。
> 下方模块结构与运行拓扑对应私有 VPS 部署的真实形态。

工作流为骨架、LLM 为大脑：确定性代码负责可靠性关键路径（收信去重、索引、审批锁、发送），
LLM 只负责判断类节点（摘要与回复拟稿）。

## 架构

```
core/      共享基础设施：配置加载、SQLite 建表/连接封装、命令审计日志
kb/        Markdown 知识库、SQLite FTS5 增量索引（jieba 分词，mtime+size 判断增量）、
           bm25 排序与出处引用；CLI `python -m kb`
mail/      IMAP 同步、双重去重、Markdown 归档、LLM 结合知识库拟稿、
           审批时 SHA-256 锁定内容 + 校验一致才发送；CLI `python -m mail`
portal/    校园门户客户端（SSO OAuth + 按需动态验证码，通知/待办/总览只读查询，
           401 静默续期一次）；站点档案不进仓库
channels/  feishu（lark-oapi 长连接：文本命令、审批卡片、event_id 去重、超时事件拦截）、
           web（标准库 http.server 移动面板：草稿编辑/审批/发送 + 协助登录页）
llm/       OpenAI 兼容 chat 客户端（第一版 deepseek-flash）
flows/     周期流程：flows.yaml 只放开关与参数，流程本体是 flows/ 下的 Python 函数
           （通知守望、每日摘要、新邮件摘要）
evals/     邮件拟稿离线评测：合成用例走真实拟稿管线（归档 → KB 索引 → LLM 拟稿），
           确定性硬门槛 + LLM 评委；CLI `python -m evals.run`
data/      运行时数据（git 忽略）：assistant.db、kb/、drafts/
scripts/   systemd 驱动的入口：邮件同步与流程调度
```

## 运行拓扑

部署在小型 Ubuntu VPS 上：4 个独立的 systemd 单元共享一个 SQLite 数据库——2 个常驻服务
（飞书长连接、Web 面板）+ 2 个定时任务（邮件同步、流程调度）。私有部署另有一个看门狗
定时器，在飞书连接断开时自动重启飞书服务。

进程间无直接通信，通过 SQLite 表协调（去重记录、草稿状态、流程状态、事件去重、审计），
各单元可独立重启而不丢状态。

## 硬保证（代码级，不靠提示词）

- 邮件去重：UIDVALIDITY+UID 主键与 Message-ID 双键落库，重启不重复处理
- 邮件发送：审批时对草稿文件计算 SHA-256 锁定内容，发送前再次校验状态与哈希，
  审批后被改动的草稿会被拒绝
- 飞书事件重投防护：按 `event_id` 去重，并对超过固定时效的旧事件直接忽略
- 命令审计：飞书消息、卡片按钮、网页面板的命令均落库并限制保留上限，
  只记结果状态，绝不记密码或验证码
- 门户会话失效：流程跳过本轮推送并发飞书提醒（限频）；用户随后可请求一次性协助登录
  链接（短时有效）。密码与二次验证码只在内存中，磁盘只保留会话 Cookie
- 代码中唯一的外发写副作用是发送邮件，必经审批门；门户访问全部只读

## 配置

复制 `config.example.yaml` 为 `config.yaml`（git 忽略）。
所有 secret 走环境变量，config 中只写环境变量名。

门户域名、表单字段与业务接口路径放在 `portal/site.local.yaml`（git 忽略）。
从 `portal/site.example.yaml` 复制后填写自己的站点档案；示例只含占位符。

## 测试

`python -m pytest` 运行全部测试。
