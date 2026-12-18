English | [简体中文](README.zh.md)

# Assistant — a lightweight always-on personal assistant

> **Note: sanitized public snapshot.** This repository is a redacted copy of a
> private, self-hosted assistant. Institution-specific details — portal hosts,
> form field names and endpoint paths, real mail/Feishu accounts and chat IDs,
> server addresses, credentials, knowledge-base data, and deployment-only ops
> scripts — are intentionally excluded or replaced with placeholders. The module
> layout and runtime topology described below mirror the private VPS deployment.

Workflows are the skeleton and the LLM is the brain: deterministic code owns the
reliability-critical paths (mail deduplication, indexing, approval locks, sending),
while the LLM only handles judgment nodes (summarization and reply drafting).

## Architecture

```
core/      Shared infrastructure: config loader, SQLite schema / connection helpers,
           command audit log
kb/        Markdown knowledge base, incremental SQLite FTS5 index (jieba tokens,
           mtime+size diff), bm25 search with citations; CLI `python -m kb`
mail/      IMAP sync, dual-key deduplication, Markdown archiving, LLM reply drafts
           with KB retrieval context, SHA-256 approval lock + verified SMTP send;
           CLI `python -m mail`
portal/    Campus portal client (SSO OAuth + optional OTP, read-only notice / todo /
           overview queries with silent session renewal); site profile kept out of git
channels/  feishu (lark-oapi long connection: text commands, approval cards, event_id
           dedup, staleness guard), web (mobile panel on the standard library's
           http.server: draft edit/approve/send + assisted-login form)
llm/       OpenAI-compatible chat client (deepseek-flash in the first version)
flows/     Periodic workflows: flows.yaml holds switches/params only; flow bodies are
           Python functions (notices watch, daily digest, new-mail summary)
evals/     Offline drafting eval: synthetic cases run through the real pipeline
           (archive -> KB index -> LLM draft), deterministic gates + LLM judge;
           CLI `python -m evals.run`
data/      Runtime data (git-ignored): assistant.db, kb/, drafts/
scripts/   systemd-driven entrypoints: mail sync and flow scheduling
```

## Runtime topology

Deployed on a small Ubuntu VPS as four independent systemd units sharing one SQLite
database: two long-running services (Feishu long connection, web panel) and two
timer-triggered jobs (mail sync, flow scheduling). The private deployment also runs
a small watchdog timer that restarts the Feishu service when its connection drops.

There is no direct IPC: processes coordinate through SQLite tables (dedup records,
draft states, flow state, event dedup, audit), and each unit restarts independently
without losing state.

## Hard guarantees (enforced in code, not through prompts)

- Mail deduplication: dual-key persistence (UIDVALIDITY+UID and Message-ID), so
  nothing is processed twice after a restart
- Email send: content is locked with SHA-256 at approval time; sending re-checks
  status and hash, so a draft edited after approval is rejected
- Feishu events: duplicate deliveries are dropped by `event_id`, and events older
  than a fixed maximum age are ignored
- Command audit: commands from Feishu messages, card buttons, and the web panel are
  recorded with bounded retention; only statuses are logged, never passwords or OTPs
- Expired portal session: the workflow skips pushing and sends a rate-limited Feishu
  alert; the user can then request a short-lived one-time assisted-login link.
  Passwords and OTPs stay in memory only; only session cookies are persisted
- Outbound email is the only external write side effect in the codebase and always
  goes through the approval gate; portal access is read-only

## Configuration

Copy `config.example.yaml` to `config.yaml` (git-ignored).
All secrets come from environment variables; the config file only holds the
variable names.

Portal hosts, form field names, and business endpoint paths belong in
`portal/site.local.yaml` (git-ignored). Copy `portal/site.example.yaml` and
fill in your campus profile; the bundled example contains placeholders only.

## Tests

`python -m pytest` runs the full suite.
