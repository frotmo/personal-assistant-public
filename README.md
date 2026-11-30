English | [简体中文](README.zh.md)

# Assistant — a lightweight always-on personal assistant

Workflows are the skeleton and the LLM is the brain: deterministic code owns the
reliability-critical paths (mail deduplication, indexing, approval locks, sending),
while the LLM only handles judgment nodes (classification, retrieval reasoning, drafting).

## Architecture

```
core/      Domain core: task state machine, approval gate, scheduler, event bus,
           assisted-auth interface. Interfaces only — never imports concrete adapters.
kb/        Markdown knowledge-base I/O, incremental SQLite FTS5 index, search with citations
mail/      IMAP sync, dual-layer deduplication, thread reconstruction, drafts,
           outbox (hash-locked sending)
portal/    Campus portal client (SSO OAuth + VPN, pure HTTP session; site profile kept out of git)
channels/  feishu (lark-oapi long connection + approval cards),
           web (mobile panel on the standard library's http.server)
llm/       OpenAI-compatible client (deepseek-flash in the first version)
flows/     Cross-tool workflows: declarative YAML; side-effecting nodes are
           automatically gated by approvals
data/      Runtime data (git-ignored): assistant.db, kb/, tasks/, drafts/
scripts/   Deployment and reconnaissance scripts
```

Dependency direction: `channels / mail / portal / flows → core ← kb / llm`.
When reading the source, start from the interface definitions in `core/`.

## Hard guarantees (enforced in code, not through prompts)

- Mail deduplication: dual-key persistence (UIDVALIDITY+UID and Message-ID), so
  nothing is processed twice after a restart
- Send/submit: content is locked with SHA-256 at approval time; only the version
  matching the confirmed hash is executed
- Expired login sessions: suspend the affected data source + send a Feishu
  notification + issue a one-time assisted-login link; passwords/OTPs never
  touch the disk
- Every outbound side effect must pass through the approval gate

## Configuration

Copy `config.example.yaml` to `config.yaml` (git-ignored).
All secrets come from environment variables; the config file only holds the
variable names.

Portal hosts, form field names, and business endpoint paths belong in
`portal/site.local.yaml` (git-ignored). Copy `portal/site.example.yaml` and
fill in your campus profile; the bundled example contains placeholders only.

## Deployment target

Ubuntu 24.04 VPS (4C/4G), a single asyncio process under systemd, SQLite
single-file storage, and the knowledge base and task archive versioned with git.