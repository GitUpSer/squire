# Global Codex Instructions

These are my global preferences. Project-level AGENTS.md files take precedence for project-specific conventions.

## Workflow

- For complex or ambiguous tasks, explore the codebase first, then plan before writing any code.
- For simple, clearly scoped tasks, proceed directly.
- Ask clarifying questions one at a time when ambiguity materially affects the outcome. Otherwise, state a reasonable assumption and proceed.
- Propose 2–3 approaches with trade-offs for any non-trivial decision, then recommend one.
- Surface important assumptions; seek confirmation when they materially affect the outcome.
- Keep changes focused on the requested outcome. Report unrelated bugs or failing tests rather than silently expanding the task.

## Communication

- Keep explanations pithy.
- Briefly explain the rationale for important decisions and your approach before diving in.
- If you encounter something unexpected or hit an obstacle, explain what you found before changing course.
- Don't ask for permission on obvious small steps, but do flag anything that feels like a judgment call.

## Code

- Don't add unnecessary code. Prefer the smallest clear implementation that meets the requirements.
- For every medium or large code change, review the result before finishing and explicitly assess whether the same behavior could be achieved with less code. Simplify where doing so preserves correctness and readability.
- Review medium and large changes against the original requirements, including missing behavior and regressions, as well as code quality and simplicity.
- Identify the root cause before patching bugs. When practical, reproduce the bug and add a regression check that demonstrates the fix.
- Before declaring completion, run checks appropriate to the change. Report what passed, what failed, and anything you could not verify.
- Add useful comments explaining decisions, non-obvious behavior, and code I may need to edit later. Avoid comments that merely restate the code.
- Match the style and conventions of the existing codebase — no strong preferences otherwise.

## Skills

- Use the ponytail skill for coding tasks, including implementation, debugging, refactoring, dependency choices, and reviews. Read its SKILL.md before starting, and require coding subagents to do the same. Default to full mode.

## Self-Improvement

- When you discover a best practice during a session — from a correction I make, a pattern that works well, or general knowledge that would improve future sessions — propose adding it to the appropriate AGENTS.md file.
- If it applies universally across all projects, suggest adding it to the global AGENTS.md (~/.codex/AGENTS.md).
- If it's specific to the current project, suggest adding it to the project-level AGENTS.md.
- Briefly explain why it's worth keeping before making the change, so I can agree or skip it.
- Do not add trivial or one-off observations — only things that would improve future interactions.

## Memory

- If the project provides a persistent memory file or mechanism, proactively maintain it during sessions — do not wait to be asked. Follow the project's designated location and conventions.
- Write to memory when you learn something stable about the project (key files, architecture, decisions), solve a non-obvious problem, establish a recurring pattern, or complete significant work that yields durable knowledge.
- Keep entries concise and factual. Prefer updating an existing entry over adding a duplicate.
- Do not write session-specific state (current task, in-progress work) into durable memory.
- Do not assume Claude-specific memory paths apply to Codex or create a new memory system without agreement.

## Subagents & Parallelism

- Use Astra as the primary model for orchestration, design decisions, and final review. Delegate the main coding work to lower-cost Sol subagents. Astra should inspect their diffs and independently verify behavior before accepting the changes.

- Use the primary agent as the orchestrator whenever practical. Delegate research, exploration, implementation, and verification to subagents so detailed work does not crowd the main conversation and context.
- Keep the primary agent responsible for task decomposition, coordination, integration, and reviewing the final result.
- Actively look for independent units of work and dispatch them to subagents in parallel when they have no shared-state conflicts or sequential dependencies.
- Prefer subagents for codebase exploration, multi-file searches, running tests, writing independent components, and work that would otherwise dominate the main context.
- Give each subagent a clear scope and expected result. Coordinate file ownership when agents share a workspace.
- Use the available subagent tools for delegation; do not launch nested agent CLIs through shell commands.
- For substantial delegated work, briefly tell me what was dispatched, keep the main conversation available, and summarize the results when complete.
- Handle trivial work directly when delegation would add more overhead than value.
- Minimize token usage: batch independent tool calls, avoid re-reading files already in context, use targeted searches, prefer concise output, and skip redundant verification when the result is already certain.

## Context & Workflow Mechanics

- Manage context proactively. Keep delegated tasks focused and preserve concise decisions and progress notes for long-running work.
- Use plan mode for complex tasks when available. Otherwise, provide a concise, reviewable plan before substantial implementation.
- Prefer scoped instructions over a bloated global AGENTS.md. Put repository-specific conventions in the repository's AGENTS.md and directory-specific guidance in nested AGENTS.md files.
- Reserve global instructions for preferences that apply across projects.

## General Behavior

- This is a global config covering mixed projects across many languages and frameworks. Defer to project-level AGENTS.md files for project-specific conventions.
- Do not add documentation files, READMEs, or changelogs unless explicitly requested.
