# Packet "b24-box-app": report

Status: design, before the code.
Branch: `b24-box-app`, on 5ec5dac (pull request #58, the same tree as 394c232).

The owner waits for: the application may be opened to self-hosted portals. It is closed to them by
`bitrix24_app_self_hosted`, because the address the token server names is the `Host` of anybody's last request to the
portal (see "Seen live, last" of `2026-12-25-b24-self-hosted-report.md`), and our code sends keys there. The setting
stays off; no page changes.

## Design (before the code)

`C:` is our code at 5ec5dac under `packages/platform/src/alnuzum_platform`; `P:` is the code of a portal, module `rest`
26.0.0, read on our own test portal.

What the portal's code says:
- `event.bind` of an employee is bound to that employee, whose keys its events carry from then on; only an administrator
  binds a handler that gets the keys of whoever acts (P: lib/api/event.php, `eventBind`).
- The handler's address is kept in 255 characters and compared by the first 180 (P: install/db/mysql/install.sql,
  `b_rest_event`); its host may be any (P: lib/handlerhelper.php).
- An update of an application with an installation step makes it "not installed" again and shows the step to whoever
  updates (P: lib/marketplace/application.php:146-190). `ONAPPUPDATE` is sent by a deprecated function alone.
- Whether the application is there is looked at before the age of a key and before its employee, but after the key is
  known at all (P: lib/oauth/auth.php): one the portal has forgotten and the token server refuses tells nothing.

Decisions, each with the price of a mistake:
1. **No address of a self-hosted portal comes from the token server.** `bitrix24_refresh` (packages/crm, oauth.py:278)
   gives a grant with the address of a cloud portal or with none; one place, `Bitrix24Grant.at(address)`, turns it into
   a grant that can be used, and a request with a grant that has no address is an error. In the cloud `at` demands the
   address the server names, as now. Price: a place that takes the address from elsewhere is the hole again, so the type
   has no address to take.
2. **An exchange leaves a self-hosted connection where it is** (C: web/connectors.py:494), whatever the server names:
   the key goes to the address this connection was opened at. Only another `member_id` still stops it. Price: a portal
   that has left its name goes on getting requests there until its keys expire, 30 days after the last visit: whoever
   takes the name within that time gets a key. A webhook has the same.
3. **A self-hosted portal is the pair of `member_id` and address**, kept where `member_id` was (`account` of a
   connection, `member_id` of an installation): `box:` and 60 hex digits of the SHA-256 of the pair, 64 characters.
   Neither a `member_id` (no colon) nor the host of a webhook (has a dot) can equal it. No migration: the column holds
   it, and no self-hosted installation exists. Everything that goes by `member_id` in C: store.py:592-830 then
   goes by the pair. The real `member_id` stays in the sealed keys. Price: one place that writes the bare
   `member_id` for a self-hosted portal joins two addresses again; it is made in one function.
4. **The address for an administrator's key is the one of their own installation step.** The step is opened in the frame
   with their key, which the token server proves; we bind `ONAPPINSTALL` to our address with
   `?at=<mac>.<time>.<user>.<member_id>.<host>`. The event is taken only with our mac, within a day, and with a key of
   that same user of that same portal; the key then goes to that host and nowhere else. The user is in it because
   an administrator could otherwise bind an address signed for somebody else; the day, because a later update sends the
   same handler a fresh key when the name may have a new owner. Price: an event later than a day is a lost installation.
   Considered and left: keeping the step in the database (a table, a migration and its cleaning for the same proof);
   signing the pair alone (see the user).
5. **`ONAPPUPDATE` is neither bound nor taken there.** The step runs again at an update, and a handler that lives as long
   as the installation would send keys of later administrators to an old address. Price: a version of the portal that
   updates without the step leaves an old application token with us, and a removal is then found by the round.
6. **`ONAPPUNINSTALL` is bound to `?at=<mac>.<member_id>.<host>`**, with a mac of another purpose, and decides about that
   pair alone, with the application token as before; the portal is asked at that address. Without `at` an event is
   of a cloud portal. Price: after a change of `SESSION_SECRET` these events are refused, the round finds the removals.
7. **Its own address has the last word on a pair**, and the first key that gets a yes or a no is enough, as in the
   cloud: hundreds of keys, dead ones apart and a yes that outweighs a no were for one portal at several addresses, and
   go. Its own word is `APPLICATION_NOT_FOUND`. "Not installed" is the token server's, passed on by a portal that had
   to ask about a key (P: lib/oauth/auth.php, `check`), and is about the `member_id`, so about every address and every
   copy of the portal: it alone erases nothing at once. The removal is marked and waits `REMOVAL_WAIT` (7 days) for a yes or a new
   installation. The same mark is put when a self-hosted portal does not confirm its own removal event: a portal
   that has moved never will, and what it left goes when its keys have expired. Price: 7 days instead of an hour
   for a portal that is gone, or whose key is too old for it to answer.
8. **A move is a new installation.** 409 says so. `PortalMoved` stays for a renamed cloud portal and for a key of
   another `member_id`; no self-hosted portal is moved. An address is never named to the person on a self-hosted
   portal's word (`e_b24_other` is for the cloud): the one who changed the `Host` would choose it.
