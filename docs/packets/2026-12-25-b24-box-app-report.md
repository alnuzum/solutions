# Packet "b24-box-app": report

Status: tasks 1 to 5 are committed, what the narrow check of access and erasing found is closed (see "Narrow check"), the
live check on a self-hosted portal has passed (see "Seen live"), the gate is green.
Branch: `b24-box-app`, written on 5ec5dac, rebased on fa49654; the commits are named here as before that.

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
   address the server names, as now; outside it no name of the server is looked at. Price: a place that takes the address from elsewhere is the hole again, so the type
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
   pair alone; the portal is asked at that address. The application token is not compared: a portal updated at another
   address has a new one. Without `at` an event is
   of a cloud portal. Price: after a change of `SESSION_SECRET` these events are refused, the round finds the removals.
7. **Its own address has the last word on a pair**, and the first key that gets a yes or a no is enough, as in the
   cloud: hundreds of keys, dead ones apart and a yes that outweighs a no were for one portal at several addresses, and
   go. Its own word is `APPLICATION_NOT_FOUND`. "Not installed" is the token server's, passed on by a portal that had
   to ask about a key (P: lib/oauth/auth.php, `check`), and is about the `member_id`, so about every address and every
   copy of the portal: it alone erases nothing at once. The removal is marked and waits
   `REMOVAL_WAIT` (7 days, from the server's first such word) for a yes or a new installation. The same mark is put when a self-hosted portal does not confirm its own removal event: a portal
   that has moved never will, and what it left goes when its keys have expired. Price: 7 days instead of an hour
   for a portal that is gone, or whose key is too old for it to answer.
8. **A move is a new installation.** 409 says so. `PortalMoved` stays for a renamed cloud portal and for a key of
   another `member_id`; no self-hosted portal is moved. An address is never named to the person on a self-hosted
   portal's word (`e_b24_other` is for the cloud): the one who changed the `Host` would choose it.

## Tasks and commits

The tasks hold each other, so the code is one commit.

| task | what | commit |
|---|---|---|
| | the design | f2c0afa |
| 1 | the grant without an address, `Bitrix24Grant.at`, an exchange that moves nothing | de25dbc |
| 2 | `portal_account`: installation, connections, removal and round by `member_id` and address; the waiting removal | de25dbc |
| 3 | the installation step signed in the address of `ONAPPINSTALL`, `ONAPPUNINSTALL` signed for its portal | de25dbc |
| 4 | the words of 409 (`e_b24_box_new`); `portal_moved`, dead keys and hundred keys of self-hosted portals gone | de25dbc |
| 2 | "not installed" that a portal passes on from the token server is not its own word | 9cc6a05 |
| | a probe that depended on the second it ran in | b7907c6 |
| | the findings of the narrow check | 662f793 |
| 5 | the cloud, webhooks, other CRMs: their probes unchanged and green; the setting is off by default | |

## Gate

On 662f793 (the repairs after it: the suites of the platform and the adapters again, green; CI ran the whole):
- ruff: all checks passed. ruff format --check: 210 files. mypy --strict with the list of `ci.yml`: no issues in 162
  files. bandit with the list of `ci.yml`: no findings. gitleaks over the commits of the branch: no leaks.
- pytest, every suite of `testpaths` in three runs: 240 passed (the two files of the application), 538 passed (the six
  solutions), 766 passed and 1 skipped (adapters, files, the rest of the platform; the skipped one is for Linux).
- The probes that depend on the clock: 24 times over on b7907c6, those of the narrow check 9 times over: green.

Red on 394c232 (counted at b7907c6, before the narrow check), by the new test file over the old code with stubs of `portal_account` (the bare `member_id`) and
`sign_at` (the old code subscribes the plain address): 70 of 113 probes. Those that say what the task asked for:

| task | probe | what the old code does |
|---|---|---|
| 1 | `test_a_key_stays_at_the_address_its_owner_opened_whatever_the_token_server_names` (8 addresses) | asks to sign in again; for a public name the key goes there |
| 1, 3 | `test_an_installation_and_an_opening_do_not_look_at_the_address_the_token_server_names` (7) | the administrator's key goes to the named address, or no installation |
| 3 | `test_an_administrators_key_goes_nowhere_without_the_step_of_that_administrator` (10) | the key goes to the named address |
| 3 | `test_an_employee_installs_nothing_at_the_portal_and_only_their_own_at_another_address` | the installation moves to the employee's server |
| 2 | `test_whoever_calls_themselves_the_portal_sees_changes_and_erases_nothing_of_it` | the portal's data is changed and erased |
| 2 | `test_a_removal_at_one_address_erases_that_address_alone` (4), `test_a_removal_event_counts_only_at_the_address_signed_for_that_portal` (4 of 5) | one installation for both addresses, erased for both |
| 2 | `test_a_portal_that_has_the_application_outweighs_the_token_server` (3 of 4), `test_the_token_servers_word_alone_waits_a_week` (24) | the data is erased at once |
| 4 | `test_a_portal_that_moved_is_told_to_install_again_and_its_old_data_goes_with_the_last_key` | the installation moves |

Guards of the new code taken out one at a time, the two files of probes run whole each time, each red: the user of the
step not compared, its `member_id` not compared, its age not looked at, the setting not looked at in the event, one
purpose for both signatures, no limit of the length, an exchange that moves a self-hosted portal, a cloud token taken at
an address of one's own, a cloud name shown to a self-hosted portal's people, the bare `member_id`, an unsigned removal of
a self-hosted portal, no mark for an unconfirmed removal, the token server's word enough (in its own answer; passed on by
the portal).

Probes gone from `test_bitrix24_box.py`, all about one self-hosted portal at several addresses: a moved portal goes on
(`test_a_moved_portal_goes_on_at_its_new_address`, `test_the_address_a_portal_has_left_cannot_have_its_data_erased`,
`test_a_round_that_finds_the_portal_moved_keeps_its_data_and_its_key`,
`test_the_word_of_an_address_the_portal_left_meanwhile_does_not_count`), an address we cannot ask (2), dead keys against a
living one (3), more keys than are tried (2), an old copy of the portal (2, now two portals). The two about an address
named by the token server are written anew under other names.

## Ruling

- Ruling (the coordinator, after the check): at an address outside the cloud nothing the token server names is looked at,
  a cloud name neither. The first version refused then, and one request under a cloud name between the step and its
  event lost the installation. Price: whoever holds a key of a cloud portal may have a portal of their own with it at an
  address of their own, with nothing of the cloud one.
- Ruling: the user of the step is part of what is signed. Brief: "the pair of portal and address". An administrator of
  the portal may subscribe any address of ours for the keys of whoever acts next, so the pair alone would let one
  person's step decide where another's key goes.
- Ruling: a step counts for a day. Price: an event the vendor's queue holds longer is a lost installation.
- Ruling: `ONAPPUPDATE` is not used on a self-hosted portal: the step runs again. Seen in the portal's code, not live.
- Ruling: the token server alone erases nothing for a week. Price, with the policy: it promises an hour, and that a
  deletion waits while the portal does not answer. A portal that answers and whose own key is known to it is
  erased at once, as before.
- Ruling: a page names no address to the people of a self-hosted portal but the one they are at. Price: 409 cannot say
  where the application is installed.
- Ruling: since when the token server says "not installed" is kept in `meta["told"]` of the portal's connections that hold a
  key: no migration, and it goes by itself when somebody opens the application. Price: none seen; without a key nobody
  asks the server.
- Ruling: a round has 15 minutes for all portals and 45 seconds for a self-hosted one, four at once; the order of the last
  round is in the memory of the process. Price: after a restart the slow ones are met once more.
- Ruling: expired keys wait for the round that asks with them, ten minutes at most (`ASKED_FIRST`), everything else that is
  due goes at once. Price: a portal in doubt that is not reached in ten minutes and whose last key turns 30 days old in
  this very round goes unasked, and what it left stays.
- Ruling: no fall back to the application token alone for a self-hosted portal's removal. Price: after a change of
  `SESSION_SECRET` removals are found by the round only.

## Narrow check

A fresh reader: no Critical, may be merged with the setting off. Closed in 662f793, each probe red on 325f9df (limits the
old code lacks were given as stubs):

| finding | probe | what is done |
|---|---|---|
| I-1: one owner of many slow names holds the round of everybody, and what is erased by its age waits for it | `test_one_owner_of_many_slow_names_does_not_hold_the_round_of_the_others`, `test_what_is_erased_by_its_age_does_not_wait_for_a_portal` | `sweep_portals`: four at once, `ROUND_TIME`, the cloud first, slow ones last, those not reached first next time; `sweep_forever` asks in a task of its own |
| I-2: a cloud name in `Host` shuts a self-hosted portal out | `test_an_installation_and_an_opening_do_not_look_at_the_address_the_token_server_names` (2 more names), `test_keys_of_a_cloud_portal_at_an_address_of_ones_own_are_of_another_portal` | the exception is gone from `Bitrix24Grant.at` |
| M-1: what an updated portal left at its old address stays for ever | `test_what_an_updated_portal_left_at_its_old_address_goes_too` | a signed removal is looked into whatever application token it has |
| M-2: the week is counted from an event an employee may cause | `test_the_week_of_the_token_servers_word_is_not_counted_from_an_event_anybody_may_have_caused` | `told_gone`: the server's own first word |
| M-4: the setting off does not close what is open | `test_with_the_setting_off_again_nothing_opened_before_works_or_is_asked` | no frame session, no adapter, no exchange, no question of a round or of an event |

M-3 and M-5 are left, see "Doubts".

The same reader looked at these repairs: 345 random lives of two cloud portals (13 662 steps) against 5ec5dac, through
`sweep_forever` too. Nothing is erased twice, a stop in the middle of a round leaves the database whole. Found and closed:

| finding | probe | what is done |
|---|---|---|
| F-1, the cloud: the last key of a portal whose removal was lost is erased before the portal is asked with it, and the data stays for ever | `test_a_lost_removal_is_found_with_a_key_that_is_due_in_the_same_round` | keys that are due wait for the round, `ASKED_FIRST` at most |
| F-2: the token server's word marks an installation made while it was asked | `test_an_installation_made_while_the_server_was_asked_is_not_marked` | `told_gone` takes the installation it was asked about |

F-3 is left, see "Doubts".

## Seen live

Our own test portal, at 325f9df with the setting on: 200 comparisons without a tunnel, 42 through one, none differs, no
`ERROR` in the journal. The frame and both events are posted by a script with real keys, the events to the addresses the
portal had stored; the removal, the age of keys and the doubt about a connection were set by hand.

| step | what came |
|---|---|
| the installation step, the event at the address read from `event.get`, an opening, a deal | written |
| a round over a portal that has the application, with keys of living and dismissed employees | nothing erased; with a dismissed one's key alone too (401 `authorization_error`) |
| a round and `ONAPPUNINSTALL` when the application is gone | erased at once |
| the token server names an inner address, then a public one of our own receiver; the exchange is due | connections active, a deal written, 0 requests at the receiver |
| the same portal under another name | 409 with the words about installing again, the data of the first name whole |
| what the portal stores | `?at=…` whole, 153 and 140 characters of 255, and it hands it to the vendor's queue as it is; the queue answers `SUBSCRIPTION_REQUIRED` |
| an event without `at`, with a spoiled one, cut, older than a day; from another employee; from an employee's own step | refused, 0 requests to the portal for the first four |
| a cloud name named to the token server | the opening and the step answered 403 for as long as it stood (I-2, closed since); standing connections did not notice |

Found there and closed: a portal has one list of subscriptions for all its names, so an installation from scratch at a
second name passed for an update, and what an earlier installation had left there stayed. Now only a subscription for the
address of this installation counts: `test_an_installation_at_one_name_is_no_update_at_another`.

## Privacy policy

Not changed, no page touched. "Keeps the portal's `member_id`" is true of the sealed keys; the installation of a self-hosted
portal holds a hash of it. "Within an hour" may be a week there (see Ruling): the owner's decision before the setting is on.

## Not proven

1. Any real `ONAPPINSTALL` or `ONAPPUNINSTALL`: without a Market subscription none comes. In particular that the vendor's
   queue keeps `?at=…` of a handler: the portal stores and passes the address whole (P: lib/api/event.php, lib/sqs.php),
   what the queue does with it is not seen. If it cut it, no self-hosted portal would install, and no key would go
   anywhere.
2. That the administrator who passes the step is the user of `ONAPPINSTALL`, and that an update shows the step: by the
   portal's code.
3. The repairs made after 325f9df on a live portal; the buttons "install" and "remove" there; an update of the version;
   the pages in a browser's frame.
4. Not run here: coverage, the live E2E, docker compose: CI does them. pip-audit: no dependency has changed.

## Doubts

- A name that changes hands within 30 days after the last visit gets the keys of the connections opened there (decision 2).
- Whoever holds a refresh token of an employee of a self-hosted portal can have a fresh access token sent to an address
  of their own by opening the page with it. Before, it opened our page alone. The tokens come to us in the frame's
  form, together with an access token, and nobody else is sent them.
- Employees who open a portal at two public names need the application installed at each: 409 tells them so.
- F-3: the signed address of a removal works whatever application token comes with it and never changes. Who learned it
  once can have an installation marked; it goes only if nobody has opened the application for 30 days and for a week more.
- M-3: a cloud portal the token server names an address outside the cloud for stays where it is, and is not asked at
  that address (before, it was moved there). Not known to happen; no key leaves the cloud by it.
- M-5: two administrators who pass the step on one day: if the vendor's queue sends one single-use key to both addresses, and
  the other one's first, that installation is lost and has to be repeated. Not known whether it does.
