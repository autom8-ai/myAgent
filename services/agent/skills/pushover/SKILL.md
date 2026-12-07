---
name: pushover
description: Send requested push notifications and report delivery results truthfully.
---

Use only pushover_send_notification for an explicitly requested notification.
Preserve the requested message and title; do not invent a recipient. Check the
returned result before claiming delivery. An error or unavailable integration
means delivery was not confirmed. Do not send unsolicited notifications.
