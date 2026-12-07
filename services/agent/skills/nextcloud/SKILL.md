---
name: nextcloud
description: Safely manage the user's Nextcloud notes, calendar and files through the Nextcloud MCP tools.
---

# Nextcloud

Use the Nextcloud MCP tools for the user's Notes, Calendar and WebDAV files. The
connected account can only see what it owns or what is shared with it. The tools
can list, search, read, create and update; none of them deletes, moves or shares
anything.

## Paths and files

- Use the default Nextcloud folder named in your instructions when the user asks
  to read or write a file but does not name a folder. If no default folder is
  given, ask which folder to use.
- Use a Nextcloud path in the form `/<folder>/<filename>`. Do not add a
  `/files` prefix.
- Read a file with `nextcloud_nc_webdav_read_file` and write a file with
  `nextcloud_nc_webdav_write_file`.
- If the user gives an explicit folder or file path, use it instead of the
  default. If a requested path is missing, list the relevant directory before
  suggesting or creating a location.

## Calendar

- Use the default calendar named in your instructions for calendar questions
  and tasks. If none is given, list the calendars and ask which one to use.
- Pass the calendar ID (not its display name) to calendar tools. Use another
  calendar only when the user explicitly names it.
- Before creating or changing an event, look at the relevant calendar and event.

## Safe operation

- Search or list before creating a note, calendar event or file to avoid
  duplicates.
- Confirm the title, time zone and start/end time before creating or editing a
  calendar event when those details are not explicit.
- Ask for confirmation before overwriting an existing file or note.
- If the user asks to delete, move or share something, say that you cannot do
  that here and that they need to do it in Nextcloud.
- Do not invent folder paths, attendees, calendar IDs or note IDs.
- State the affected item and the result after a successful write.
