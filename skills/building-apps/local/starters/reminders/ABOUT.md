---
description: A page for editing reminders with private scheduled routes.
---

In a fresh workspace, use the test store for the steps below.

A shared page lets visitors create, move and cancel reminders by slot.
Anyone with access can edit every slot. The POST marks a reminder due
in the app. Refresh to see it. There is no external notification.

```sh
cp -r skills/building-apps/starters/reminders/app skills/building-apps/starters/reminders/tests .
ws-pytest -v
```

In test_app with `bind={"db": "testdb"}`, type a note into `#note` and
`2030-01-02T09:00Z` into `#due`. Click `#save` and assert the note appears.
Click `#edit-1`, change the time to `2030-01-02T10:00Z` and save again.

```sh
ws-app-cron list
ws-app-cron run reminder-1 2030-01-02T10:00Z
ws-app-cron list
```

The first list shows only the new time. The second is empty. Reopen the
bound page and assert the row says Due. Editing just the note keeps it Due. Use a new due time to rearm it.
