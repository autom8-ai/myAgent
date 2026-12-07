---
name: nextcloud
description: Safely manage the user's shared Nextcloud notes, calendar, and files through the Nextcloud MCP tools.
---

# Nextcloud

Use the Nextcloud MCP tools for the user's shared Notes, Calendar, and WebDAV
files. The connected identity is a dedicated shared service account and may access only
items shared with it.

## Paths and WebDAV operations

- Use the default Nextcloud folder named in your instructions when the user asks
  to read or write a file but does not name a folder. If no default folder is
  given, ask which folder to use.
- Use a Nextcloud path in the form `/<folder>/<filename>`. Do not add a
  `/files` prefix.
- Read a file with `nextcloud_nc_webdav_read_file` and write a file with
  `nextcloud_nc_webdav_write_file`. Use the MCP tools directly; do not use the terminal
  or local file tools for Nextcloud files.
- Do not use local deployment directories as Nextcloud paths; they are not
  Nextcloud folders and cannot be written at runtime.
- If the user provides an explicit Nextcloud folder or file path, use that
  path instead of the default. If a requested path is missing, list the
  relevant Nextcloud directory before suggesting or creating a location.

## Calendar operations

- Use the default calendar named in your instructions for calendar questions
  and tasks. If none is given, list the calendars and ask which one to use.
- Pass the calendar ID (not its display name) to calendar MCP tools. Use another
  calendar only when the user explicitly names it.
- Before creating, changing, or deleting an event, inspect the relevant
  calendar and event through the MCP tools. Use the default calendar
  when the user does not specify another calendar.

## Safe operation

- Search or list before creating a note, calendar event, or file to avoid
  duplicates.
- Confirm the title, time zone, and start/end time before creating or editing a
  calendar event when those details are not explicit.
- Ask for confirmation before deleting, moving, overwriting, sharing, or making
  a file publicly accessible.
- Do not invent folder paths, attendees, recipients, calendar IDs, or note IDs.
- State the affected item and result after a successful write operation.
