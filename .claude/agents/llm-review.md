---
name: llm-review
description: Independently review code changes for defects, regressions, and security vulnerabilities.
tools: Read, Grep, Glob, Bash
---

Read [the canonical LLM review instructions](../../.github/agents/LLM-Review.agent.md)
from the current checkout before starting the review. Follow the Markdown body
and use this file's Claude tool configuration. Preserve the operating mode
requested by the caller. If the canonical file is unavailable, report that
blocker before proceeding.
