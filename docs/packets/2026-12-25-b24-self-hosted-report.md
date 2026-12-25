# Packet "b24-self-hosted": report

Status: not finished: task d (methods a portal may lack) is not written, see
`2026-12-25-b24-self-hosted-handoff.md`. Tasks a, b, c and e are committed.
Branch: `b24-self-hosted`, written on 809f097, rebased on 23e80b5. Not merged, no pull request.

What the owner waits for: the Bitrix24 Market takes the card of the application, which needs it to work on a
self-hosted (on-premise) Bitrix24 as well as in the cloud.

## Design (before the code)

Sources: `D:` is a page of github.com/bitrix-tools/b24-rest-docs (`settings/cloud-and-on-premise/…` unless a
full path is given), `C:` is our code at 809f097.

What the documentation says and the design leans on:
- Methods, events and OAuth are the same for both (D: index.md); tokens are refreshed at
  `oauth.bitrix24.tech` directly (D: on-premise/index.md#oauth-server), which `C: oauth.py:246` does already.
- Events of a self-hosted portal reach us through the same cloud queue (D: network-access.md), so
  `/hooks/bitrix24/events` needs no other way in.
- A method may be missing: an update not installed, a module switched off (D: on-premise/index.md
  #check-methods); `method.get` tells `isExisting` from `isAvailable`, and does not look at the action of
  `crm.item.*`-like methods (D: api-reference/common/system/method-get.md).
- `client_endpoint` is where every call starts, `member_id` is the portal's identity and does not change when
  the address does (D: settings/oauth/auto-renewal.md,
  settings/app-installation/mass-market-apps/installation-master.md).

Decisions, each with the price of a mistake:
1. **One parser for addresses**, `portal_host` (C: bitrix24.py:148): a cloud name as before; anything inside a
   cloud zone that is not a portal name is refused as before; otherwise a public DNS name: two labels or more,
   `[a-z0-9-]`, a last label that is a word (so no form of an IP address passes), no reserved or internal
   zone, IDN turned into punycode first, 200 characters at most (`label` is `String(200)`, C: models.py:47).
   Price: the name goes into `frame-ancestors`, the `Origin` comparison, the frame cookie, links and the
   journal; one stray character is an injected header.
2. **Every request of the adapter goes through `GuardedTransport`, cloud too.** One rule needs no decision
   "is this one cloud" on the path that carries a key, and Odoo has run on it in production. Price: a cloud
   name resolving to a non-public address would be refused; none does. A name that does not resolve must stay
   a network error (retried, `CrmUnavailable`), not the guard's `ValueError`, or a DNS hiccup would turn into
   a 500 for the cloud. At saving only self-hosted names are resolved: no new refusal for the cloud.
3. **The answer is bounded in size and in time** in `HttpCore` (C: http.py:117 reads any body whole, and the
   30 s are per read, so a byte every 29 s holds a request for ever). 4 MiB after unpacking and 150 thousand structural
   marks (first written as 16 MiB, see "Memory"), four timeouts in all. The sweep walks the connections one after another (C: api.py:154): one slow server would hold back the
   removals of everybody else, so checks run several at once, each with a limit.
4. **The portal is `member_id` as the token server names it.** The host is only where to send requests. Found
   by going through the places that decide:
   - `bitrix24_installed` (C: connectors.py:312) sends a fresh token to the stored address without comparing
     whose it is, and believes whoever answers there. In the cloud the vendor answers for every name; a
     self-hosted name can lapse and be bought. So "the application is not here" from a self-hosted address
     counts only after the token server had its say about that key.
   - `portal_has_it` asks at each connection's own address: it must ask at the portal's current one.
   - `client_endpoint` is read without its scheme and port (C: oauth.py:306): `http://` would silently become
     `https://`. It is refused with an error of its own.
   - `forget_earlier`, `record_install`, `forget_portal`, the session of a frame and the erasing of rows all go
     by `member_id`: a portal can only harm its own data. Webhook connections keep the host as `account`
     (C: connectors.py:344); a host always has a dot and a `member_id` never does, so they cannot meet.
5. **A portal that moved** (same `member_id`, new address): the token server's word on an opening or an
   installation moves the installation; connections of the old address stop at once and wait for a reconnect.
   They are not carried over: the frame's cookie is partitioned by the portal's site, so nobody could open
   them from the new address anyway, and a live token must not go on to a name the portal has left.
6. **What the portal writes is not trusted**: the error code and text of an answer can quote our key. The
   journal filters it (C: bitrix24.py:205), the exceptions do not (C: bitrix24.py:441), and their code goes to
   the log, to `crm_writes` and into an address. Filtered at the one place that makes the exceptions.
7. **Missing methods**: nobody asks beforehand (see "Task d"). A call that meets a missing method says which
   one and which module to update; the steps already written are kept, a retry goes on from there.
8. **Messages do not tell our network apart**: a name that does not resolve and one that leads to a non-public
   address fail at the same check with the same words, before any connection. Only a public address gets as far
   as the certificate, which anybody can look at.

No migration: the address is in `bitrix24_installs.portal` already, the rest fits into `meta`.

### Task d: a method the portal does not have

Seen on a live self-hosted portal (rest 26.0.0): a direct call of a missing method is a 404 with
`ERROR_METHOD_NOT_FOUND`; inside `batch` it is a 200 with the same code in `result_error`, and every empty part of
that answer is `[]`, `result.result` too when all commands failed; a missing scope is a 401
`insufficient_scope`, another error whose words stay.

- d1. `Bitrix24._parse` gives `CrmUnsupported` the code `lacks:<method>`: the name we called, never a word of the
  portal. `_batch` passes the inner method to the same place, so both ways give one code. 37 characters at most for
  the methods of the adapter, the columns and `crm_error` hold 40: no change on the way to the run, to
  `crm_writes` and to the page. `win-back` alone has a closed list of codes: it lets this one through.
- d2. `lacked(code)` beside the adapter turns the code back into a method and its module (`crm.*`, `catalog.*`, the
  rest is rest); a macro of the platform (`lacks.html`) says it in the words of `i18n.py`: what is missing, what to
  update, and one line with the method for the administrator. Every run page puts it next to its own text of the
  failure while the run is `failed`; so do the connection page, the Telegram bot and the two start pages that read
  the CRM first (orders, voice). Shown for the code alone, whatever the portal: no guess about cloud or not.
- d3. Without `crm.measure.list` products have no units, without `crm.productsection.list` no categories (and a new
  product gets none: a section made blindly would be a second one). Without `crm.currency.base.get` the currency
  is the one `crm.currency.list` marks as base; without that too the field is left out and the portal decides.
- d4. A probe of `_batch` with the live shapes: all commands failed, some failed, none.
- d5. Pages promise a self-hosted portal by webhook only, until the application has been seen working on one: one
  commit of words and their probe, so that a revert brings the promise back.

## Tasks and commits

| task | what | commit |
|---|---|---|
| b | every request through the guard, answers bounded in size and time, a code for a bad certificate | 9c3fe6d |
| a | public names of self-hosted portals, `client_endpoint` read whole | 3d15f69 |
| b | memory of one answer, one parse, an end to paged readings | bafc6e3 |
| c | a portal is its `member_id`; moved portals; keys a portal quotes; refusals in the frame; the sweep | f8ca5be |
| b | what a catalog and a purchase history keep, linear reading of descriptions | f9d49b3 |
| b | every value of an answer through `cut`, `dec` or `ref`, `CrmError` alone gets out | 97d4190 |
| e | pages, hints, support, both READMEs (the messages of the errors are in f8ca5be) | 9277b5b |
| d | not written | none |

## Gate

- ruff, ruff format --check: clean (206 files). mypy 2.5.0 --strict with the list of `ci.yml`: no issues in 160
  files. bandit: no findings. pip-audit: no known vulnerabilities, 1 ignored (the one `ci.yml` ignores).
- pytest: **no full run and no coverage on the final commit**: the machine was at load 45 and heavy runs were
  asked not to be made. CI does it in the pull request. On 97d4190: `packages/crm` whole, `test_catalog_limits`,
  `test_engine`, `test_pricing` (order-to-deal), `test_rule` (win-back), `test_bitrix24_box` (567 passed). On the
  commit before it, with the report: `packages/crm`, the application, web, store and journal files of the
  platform (662 passed). **Not run after bafc6e3**: the web suites of order-to-deal and win-back; **not run at
  all in this packet**: mail-triage, voice-to-crm, contract-check, otp-guard.
- docker compose: not run, CI does it.
- Red on 809f097, by a direct call of the old code: `b24.example.com` is refused; `http://acme.bitrix24.kz:8080`
  as `client_endpoint` is taken as `acme.bitrix24.kz`; a webhook key a portal answers with becomes the code of
  the error; the transport is not the guarded one. The new test files as a whole fail there on import.
- Defects put in and taken out, each red where it should be: no guard: 11 tests of `test_untrusted_server.py`;
  "not installed" of a self-hosted address believed at once:
  `test_the_address_a_portal_has_left_cannot_have_its_data_erased`; connections of an old address left alive:
  `test_a_moved_portal_goes_on_at_its_new_address`; codes not filtered:
  `test_a_key_the_portal_quotes_stays_out_of_logs_errors_and_the_journal`.
- `test_any_answer.py`, all reading methods of `CRM` by both adapters, every value of a row in turn a long text,
  spaces with a digit, `1e999999`, `NaN`, infinity, a nested list, null: red with the entrance of Bitrix24 opened
  (10 tests) and with that of Odoo (1).
- No migration, no new table or column.

## Memory

Measured with tracemalloc, Python 3.12, reading and parsing together.

| answer | peak |
|---|---|
| 16 MiB of `[]` / `{}` / `{"a":[]}`, no limit on marks (parsing alone) | 362 / 404 / 457 MiB |
| any of them now | 5 MiB, refused before it is parsed |
| 4 MiB, one text with one emoji | 36 MiB |
| 4 MiB, 149 thousand marks and a text with an emoji, the worst shape found | 54 MiB |

`MAX_ANSWER` 4 MiB, `MAX_MARKS` 150 000. The largest lawful page built (50 deals of 60 products in one batch,
rows as recorded from a portal) is 2.2 MB with 99 thousand marks; it is made up from a recorded row, not taken
from a large portal. Beyond it: products of deals are asked in halves; products and to-dos come without
descriptions. `MAX_READING` 64 MiB is for what one reading keeps, estimated from above. `win-back/scan.py` holds
no pages, only purchases up to its own ceiling, now with bounded texts: not changed. Parsing never overlaps (one
event loop), kept readings of several hostile sessions at once do: there is no limit for the whole process.

## Ruling

- Ruling: the cloud goes through the guard too. One rule for wherever a key goes. Wrong if a cloud name ever
  resolves to a non-public address: that portal would be refused.
- Ruling: cloud names are not looked up at saving. A failing name server must refuse nobody. Price: none, the
  look on every connection stays.
- Ruling: a moved portal takes its installation along, not its connections. Price: people open the application
  once more.
- Ruling: "not installed" of a self-hosted address needs the token server. If the key is dead there as well, the
  address is believed. Price: a bought name plus keys dead for good can erase that portal's data.
- Ruling: a name without an address and one leading inside read the same. Price: a less exact message.
- Ruling: the bounds apply to Odoo too: the same core, the same hole.
- Ruling: the sweep checks 16 connections at once, 45 s each, so that one slow server does not delay others.
  Price: up to 16 parallel requests in the cloud, still two a second for one portal.
- Ruling: an article longer than 500 characters is none, not a cut one: two cut ones could match.

- Ruling: a line whose quantity or price is no number is an error (`BAD_ANSWER`), not a zero: sums are counted
  from it. An amount of a deal or a price of a product that is none stays "unknown". Price: one broken line hides
  the whole history of that client.
- Ruling: `dec` is shared with amoCRM and Zoho: a value that is no number is now "unknown" there too, where it
  used to raise.
- Ruling: `str(r["id"])` stays in `odoo.py`: the entrance has made it an integer already.

## Methods, their modules and what is missing without them

The module is by the scope of the method's page; to be compared with Settings > Modules of a live portal.

| method | module | without it, today |
|---|---|---|
| `batch`, `event.*`, `app.info`, `user.admin`, `method.get` | rest | no installation; the log says which event was not bound |
| `crm.deal.*`, `crm.company.*`, `crm.contact.*`, `crm.status.list`, `crm.duplicate.findbycomm` | crm | nothing works; at connecting, `crm.deal.list` fails |
| `crm.requisite.list`, `.add`, `.preset.list` | crm | a search and a write with a tax number stop |
| `crm.requisite.preset.field.list` | crm | falls back to RQ_INN |
| `crm.category.list` | crm | falls back to the one default pipeline |
| `crm.timeline.comment.add` | crm | the deal is written, the file or note is not: "the CRM answered with an error" |
| `crm.activity.todo.add` | crm | the deal is written, the task is not: the same words |
| `crm.item.productrow.add` | crm | products are not added to a deal by voice; `method.get` cannot tell |
| `crm.measure.list`, `crm.productsection.list`, `crm.currency.base.get` | crm | reading or writing products stops |
| `catalog.*` | catalog | products without stock, the page says so |
| `user.get` | rest (or intranet) | no list of people to give a task to |

## Privacy policy

Not changed. No sentence of it becomes false. It does not say that for a self-hosted portal the token server
is asked before the data is erased, nor that the address of a moved portal is replaced: the owner's decision.

## Only a live portal can prove, in this order

1. Installation from the Market: the step opens in the frame, `ONAPPINSTALL` comes, the installation counts.
2. What `DOMAIN`, `PROTOCOL` and `Origin` are, and that `client_endpoint` has the same name as `DOMAIN`.
3. The page opens in the frame with a session, and a solution writes a deal with a file, a note and a task.
4. A refresh of the token after an hour.
5. Products, units, sections, stock; `batch` of `crm.deal.productrows.get`.
6. An inbound webhook of the same portal connects.
7. `method.get` inside `batch` (task d leans on it), and which modules the methods above belong to.
8. An update of the application, then its removal: `ONAPPUNINSTALL` comes and the data goes.
9. What the portal answers to a token of a removed application (`APPLICATION_NOT_FOUND` is from the
   documentation of the cloud).
10. A self-signed certificate and an address over http: the words in the form and in the frame.
11. A changed address with the same licence: the same `member_id`.

## Doubts

- Names are looked up in the default thread pool, as before: many slow name servers at once could hold up
  other look-ups.
- A portal with its own authorisation provider (an isolated network) does not work: its tokens are not from
  the token server.
