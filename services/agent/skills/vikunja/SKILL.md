---
name: vikunja
description: Use when the user asks to create, find, review, update, or complete tasks in Vikunja.
---

# Vikunja

Use the `vikunja_tasks_*` and `vikunja_projects_*` tools for task and project work in Vikunja. Do not
substitute local task lists or browser/API requests.

## Task operations

- Search or list relevant tasks before creating one to avoid duplicates.
- Use the project the user named or one clearly established by the conversation.
  If none is named and your instructions state a default Vikunja project, use
  that project (find its id with `vikunja_projects_list`) and report it.
  Otherwise, if the project is unclear, list the available projects and ask
  which to use; do not guess.
- Preserve the user's title and details. Do not invent a due date, priority,
  assignee, label, or description. Leave optional fields unset when omitted.
- For updates and completion, inspect the matching task first and change only
  what the user requested.
- Never delete tasks. If a request cannot be completed with the available MCP
  permissions, explain which permission or detail is missing.
- Check the MCP result before confirming a create or update. Report the task
  title, project, and any due date that was actually saved.
- If Vikunja is unavailable or rejects the request, report that result and do
  not claim the task changed.

Send dates as RFC 3339 with a UTC offset, for example `2026-11-03T20:00:00-05:00`
for 8 pm at that offset. The server adds the configured timezone's offset to a date sent without one, but
include it yourself. If a create or update fails, read the `detail` in the result and fix that
argument. Do not create a second task to work around a failure: update the one you created.

Use task due dates for reminders. Never invent or schedule notifications through
a task reminder field without a supported tool.
