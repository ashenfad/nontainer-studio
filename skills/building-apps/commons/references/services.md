# Use another session's service

For a user's question about their real schedule, query the live service
from ordinary Python. Run `ws-service ls` first and reuse a matching local
alias. If the service is missing, find its description and verify the
provider and routes before binding. For example,

```sh
ws-commons search calendar
ws-commons info agenda
ws-service use agenda --as calendar
```

```python
from host import services
events = services.get("calendar", "/api/events", {"day": "2030-01-02"})
```

A failed read leaves the answer unknown. Report the problem. If the
service lacks a route you need, ask the user about adding it in the
provider session. Installing a client library leaves services unbound.

A draft handler can import the same `services` object. Plain `ws-curl`,
ordinary Python and preview reach live data. `test_app`, `ws-pytest` and
`ws-curl --env test` share isolated data across the app and its services.
To test realistic conflicts, start with `ws-env reset test --copy-live`.
Inspect provider state through the service. `testdb` shows only your app's
local test data.

To offer your own service, describe its inputs, returned data and side
effects in `shared/agenda/ABOUT.md`. List the exact public routes in
`shared/agenda/service.toml`. Only include writes you intend to share.

```toml
[service]
routes = ["GET /api/events", "POST /api/events"]
```

Run `ws-service check agenda` and commit your offer and handlers. Visible
peers can bind every offered route. Check `ws-service consumers agenda`
before changing a route. Removing a route takes effect on the next call.
For new routes, consumers must remove the old binding and bind again.

Service calls work between this user's sessions. Do not rely on them in
published apps or scheduled app handlers.
