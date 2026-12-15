# Public access for Todo and Calendar

Todo and Calendar can work from the internet without Tailscale, while admin and the link to a chat
service stay reachable only over the tailnet.

## Two ways in

| Route | Address | Who | What is allowed |
|---|---|---|---|
| Tailnet | `https://<host>.<tailnet>.ts.net:8443` | devices on the tailnet | everything, as now |
| Public | `https://<host>.<tailnet>.ts.net:10000` (Tailscale Funnel) | anyone on the internet | Todo and Calendar only, approved devices only |

- Funnel makes the VPS reachable from the internet through Tailscale's relays;
  no firewall port opens on the VPS and Tailscale handles the certificate.
  Pick a free port for Funnel (10000 here).
- Funnel forwards to a **separate local port** of the todo server
  (for example `127.0.0.1:8001`, set by `TODO_PUBLIC_PORT`). The server knows a request is public because of the port
  it came in on, not because of a header a client could forge. Both listeners
  run in the same process (the live-update notifier is in-process).
- The public address is a different web origin from the tailnet one: logins,
  installed apps, offline data and push subscriptions are separate per origin.
  A device uses one or the other.

## What the public port allows

Allowlist, everything else answers 404 (not 401, so nothing reveals what
exists):

- Static files of `/todo/` and `/calendar/` (and what they load: icons,
  manifest, service workers).
- The API calls Todo and Calendar use: sync, items, lists and members, me,
  events (live updates), focus, push subscribe/unsubscribe and key, calendar
  data and sync, logout, and the public login calls below.
- Not allowed: `/chat/`, `/api/agent/*`, `/api/bridge/*`, `/api/admin/*`, the
  admin app, connecting a Google or CalDAV account (OAuth start and callback,
  account create/delete). Accounts are stored on the server per user, so they
  are connected once over the tailnet and then work from both routes.

The check is in the server (path allowlist per listener), with a test that
walks every registered route and asserts the public port's answer, so a new
endpoint is closed on the public port unless it is added to the list.

## Sign-in from outside: device approval

- On the public port, a correct username and password do **not** give a token.
  They create a **pending device** ("Ana · Android Chrome", with the time and
  coarse IP) and the page shows "Waiting for approval".
- The admin user gets a push notification "New device wants to sign in:
  Ana · Android Chrome". Approval happens in the admin app (tailnet only).
- The waiting page polls; once approved it receives its token and continues.
  A pending device expires after 15 minutes; a rejected one is told so.
- Wrong passwords: a limit per username and per IP (e.g. 5 per 15 minutes),
  then a lockout with a growing delay; failures are logged with the IP.
- On the tailnet port, login works as now (no approval).

## Devices

- Every token belongs to a device: name, route (tailnet or public), created,
  last used, last IP (coarse).
- Public tokens: long lived (e.g. 90 days since last use), revocable.
- Admin app shows all devices of all users with Revoke; each user can see and
  revoke their own devices in Todo settings.

## Admin app (tailnet only)

A small separate app at `/admin/`:

- Pending sign-ins with Approve / Reject.
- Devices per user with last use and Revoke.
- Users: create, reset password, revoke all tokens (moved from the Todo admin
  pages, which are removed from Todo).
- Sign-in attempts: recent events (failed, locked, pending, approved,
  rejected, ok), per-day totals for 30 days, and how many public requests got
  404 per day with the top paths. The server also writes each public 404, 401,
  413 or 429 and each sign-in event to the journal under the logger
  `todo.public` (failed ones as warnings), without query strings or bodies:
  `journalctl -u todo | grep 'public 404'`. Events are kept 30 days,
  at most 10 000.

## Hardening

- Security headers on both ports: Content-Security-Policy, `X-Content-Type-Options`, `Referrer-Policy`,
  `frame-ancestors 'none'`, and HSTS on the public port.
- Request size limits: 1 MB on the public port, 8 MB on the tailnet port, 64 KB for sign-in and the error log.
- Public port: a request line and headers must arrive within 10 s, and a body within 10 s (else 408).
  At most 30 connections and 20 requests at once per client address. Behind the Tailscale proxy every
  connection comes from 127.0.0.1, so these per-address caps do not apply there and only the deadlines
  protect the port. Forwarded headers are trusted only from 127.0.0.1 and ::1.
- The access log shows paths without query strings.
- A password reset (todo-admin or admin app) ends all logins and push subscriptions of that user. Bridge
  keys stay valid; renew or remove them by hand.
- Use strong passwords (12 characters or more) for every user.

## Switching Funnel on

Funnel is a VPS change you make yourself. Set `TODO_PUBLIC_PORT` (the local public listener, for example 8001), then:

```bash
ssh vps 'tailscale funnel --bg --https=10000 http://127.0.0.1:8001'
```

Install the apps from the public address, sign in, approve the device in the admin app, and test from mobile data.
