# Packet "b24-self-hosted": report

Status: every task and every finding of the narrow check are committed, but for M4, left as a known limit. A second
check, of access and erasing alone, found two ways to lose the data of a living portal: closed, see "Second check". A
self-hosted portal connects by an inbound webhook; the application is closed to it by a setting that is off, see "Seen
live, last". Pull request #58.
Branch: `b24-self-hosted`, written on 809f097, rebased on 23e80b5.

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
     self-hosted name can lapse and be bought. So of a self-hosted portal the token server is asked first, and
     the question goes to the address it names; every exchange keeps its new key.
   - The `member_id` a request names proves nothing: whoever sent the token wrote it. It may honestly be another
     one (a portal registered anew, seen live), so only the token server's counts.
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
| d1 | a missing method is named: `lacks:<method>`, in the run and in the journal of writes | e0b9c01 |
| d2 | the words: run pages, start pages, connection page, bot, stock of an order; connecting | adccbe7, b420f40, 905368c |
| d3 | products without units or categories, the portal's currency from the list or left out | 493d1d9 |
| d4 | probes of a batch with the live shapes | d569309 |
| d5 | support promises a self-hosted portal by webhook only | 86bbd9a |
| check C4, M1 | an exchange of tokens goes to its end and keeps the key; a moved portal keeps its data | 4038024, 173dbf9 |
| check I1 | a round holds fewer database connections than half the pool | 4e4fcbf |
| check I2 | names are looked up in threads of their own, 5 s at most | 251869e |
| check C1 | stages: 100 pipelines, one count of memory for readings of several answers | 91b7d5b |
| check M2, M3, M5, M6 | small faults said in words, ours logged | fd5b7cb |
| check C3 | words of a catalog worked out once, matching outside the event loop | e18186b |
| check C2 | a limit in bytes for a catalog, for a cache and for all catalogs alive; the words of a refusal | cd34754, db7673b, c989f1c, 55c2b43 |
| live | a portal is the `member_id` of the token server alone | 3e0f5f6 |
| live | a portal that could not check our token is tried again, not taken for a lost access | see "Seen live" |
| live | without the Market subscription a self-hosted portal reads what is missing | a733f00 |

## Gate

On 5e6d56d (the code of 173dbf9 and eebe2d2; after it only this report):
- ruff: all checks passed. ruff format --check: 210 files. mypy 2.5.0 --strict with the list of `ci.yml`: no issues in
  162 files. bandit with the list of `ci.yml`: no findings. gitleaks over the commits of the branch: no leaks.
- pytest, every suite of `testpaths` in three runs: 218 passed (store, api and the two files of the application), 522
  passed (order-to-deal, voice-to-crm, contract-check, mail-triage, win-back, otp-guard), 701 passed and 1 skipped
  (adapters, files, the rest of the platform; the skipped one is for Linux). mail-triage, voice-to-crm, contract-check and the web suites of
  order-to-deal and win-back, not run before 97d4190, are among them.
- Not run here: coverage, the live E2E, docker compose: CI does them. pip-audit: not repeated, no dependency has
  changed since it was clean.

Red on e6ae806. Where the old code lacks a name the probe asks for (`look_up`, `RESOLVE_TIME`, `POOL_SIZE`,
`exchanges_over`, `lacked`), it was given a stub without the new behaviour, so each fails for the fault itself.

| finding | probe | what the old code does |
|---|---|---|
| C1 | `test_stages_of_a_portal_with_pipelines_without_end_are_bounded` | 70 000 pipelines read |
| C4 | `test_a_round_that_finds_the_portal_moved_keeps_its_data_and_its_key` (4 cases) | an hour-old single-use key: the data is erased; the others ask the old address once more |
| C4 | `test_a_portal_at_an_address_we_cannot_ask_is_not_erased` | the data is erased |
| I1 | `test_a_round_leaves_the_pages_their_database_connections` | all 10 connections held |
| I2 | `test_silent_name_servers_do_not_hold_the_look_ups_of_others` | a thread of the common pool for each repeat |
| I2 | `test_a_name_server_out_of_time_is_a_network_error_and_is_tried_again` | no limit, no repeat |
| M1 | `test_a_caller_out_of_time_does_not_lose_the_new_token` | a second exchange |
| M1 | `test_the_service_stops_after_the_exchange_under_way` | the new key is lost |
| M1 | `test_an_exchange_nobody_waits_for_may_fail` | the refusal is lost, the connection stays active |
| M2 | `test_a_name_that_fails_between_the_check_and_the_write_is_said_on_the_page` | `Unresolved` leaves the route |
| M3 | `test_a_broken_record_of_tls_is_a_network_error`, `test_a_retry_after_in_other_digits_is_no_number` | `SSLError`, `ValueError` |
| M5 | `test_an_encoding_that_packs_nothing_is_read_as_it_is` (3 cases) | `BadEncoding` |
| M6 | `test_a_fault_while_reading_an_answer_leaves_its_class_in_the_log` | nothing in the log |
| `member_id` | `test_a_portal_that_names_another_member_id_works_as_itself_and_touches_nothing_of_the_named` | 403 |
| C2 | `test_a_catalog_too_heavy_for_the_memory_is_refused_by_name_and_not_read_to_the_end`, `test_kept_catalogs_stay_within_their_weight_and_the_first_read_leaves_first`, `test_catalogs_together_meet_a_ceiling_the_large_first_and_the_small_too`, `test_a_slow_crm_does_not_hold_its_catalog_longer_than_its_time` | no limit; the last two are red on the first cut of the fix, which had none for all catalogs together |
| C2 | `test_a_catalog_too_large_is_refused_in_words_that_say_what_to_do`, `test_a_note_goes_without_a_catalog_that_is_too_large` | red before db7673b: "could not be read" |
| C3 | `test_a_large_catalog_does_not_stop_everybody_else`, `test_the_longest_line_over_a_catalog_of_words_is_quick`, `test_every_look_into_the_catalog_is_outside_the_event_loop`, `test_the_catalog_is_searched_outside_the_event_loop` | a line cuts every name into words, on the event loop, which stood for 3 s over three lines |
| subscription | `test_an_opening_without_an_installation_names_the_subscription_to_a_self_hosted_portal` | the words for the cloud |
| d1, d2 | `test_missing_method.py` of order-to-deal, `*_without_the_method_*` of the other four, `test_a_check_that_meets_a_missing_method_says_what_to_update` | `ERROR_METHOD_NOT_FOUND`, no words |
| d3 | `test_products_are_read_without_units_or_categories`, `test_the_currency_is_the_portals_or_left_to_it` | reading and writing stop |

Green there too, kept as guards: `test_a_portal_registered_anew_at_the_same_address_is_another_portal`,
`test_a_removal_that_matches_two_installations_removes_neither`, a caller that gave up waiting. The batch of d4 had no
fault: its probes are red there only for the new code. `test_two_exchanges_of_one_connection_both_let_their_locks_go` is
red on a733f00, a fault of this packet's own, fixed in 173dbf9.

Earlier in the packet:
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

## Second check: access and erasing

A fresh reader went through installation, opening, update, removal and the round for a way to read, change or erase
without the right to, and for a way to lose a living key. Nobody without a right gets at another portal's data, nothing
waits for ever (1135 exchanges in a storm of moves and removals), nothing is weaker for the cloud and the other CRMs.
Found and closed, each probe red on 55c2b43:

| finding | probe |
|---|---|
| the dead key of one employee was believed before the living key of another was asked: after a move the old address could have the whole portal erased | `test_a_dead_key_does_not_speak_for_a_portal_another_key_of_which_lives`, `test_a_living_key_of_a_portal_we_cannot_ask_outweighs_the_dead_ones`, `test_more_dead_keys_than_are_tried_prove_nothing` |
| any refusal of the token server passed for a dead key: 429, 403, a page of maintenance, our own secret refused | `test_a_refusal_that_is_not_of_the_key_does_not_make_it_a_dead_one` |
| the answer of an old address counted even when the portal had been opened at the new one meanwhile | `test_the_word_of_an_address_the_portal_left_meanwhile_does_not_count` |
| "removed" from an old copy of the portal, which has the same `member_id`, erased the portal that goes on (as before the packet for any second address; whether the token server keeps copies apart is not known) | `test_a_removal_from_an_old_copy_leaves_the_portal_that_goes_on`, `test_a_removal_from_an_old_copy_waits_for_a_portal_we_cannot_ask` |
| a key the server names another `member_id` for was used up, thrown away and then called dead | `test_a_key_of_a_portal_registered_anew_is_kept_and_not_called_dead` |

Now the token server is asked with every key first, a hundred at most. The address is believed only when all of them are
dead, and dead is `invalid_grant` alone. Seen live on the token server, 400 each: `invalid_grant` for a refresh token
that works no more, `invalid_client` for a wrong secret, `wrong_client` for a wrong id; the last two do not spend the
token. The key of a deactivated employee is renewed as if nothing had happened, and the portal answers it 401
`authorization_error`: unclear, the next key is asked. Of a removed application the token server says 401 `NOT_INSTALLED`
and the portal 401 `APPLICATION_NOT_FOUND`, both known to `application_gone`; the removal was made by hand, step by step
as the portal does it for an application of the Market. A real removal with every key dead is found as before
(`test_a_removal_is_found_when_no_key_of_a_self_hosted_portal_works`).

## Seen live, late: a portal that cannot reach the token server

A self-hosted portal asks the token server about every token it has not seen, waits 15 seconds and answers us 401
`CONNECTION_ERROR`. Any unknown 401 was a lost access for us: an installation was refused, its only event gone, and a
living connection asked to sign in again, after each hourly exchange. Now such a request, which has run nothing, is
sent twice more, and then the CRM is "unavailable". The same goes for `OVERLOAD_LIMIT` of an application the portal
holds back, a 401 too by the portal's own code (`rest/lib/oauth/auth.php`), not seen live. That code checks the
application before the employee, so a removed application is told by the key of a dismissed employee as well. Probes:
`test_a_token_the_portal_could_not_check_is_not_a_refused_one`,
`test_an_installation_survives_a_portal_that_could_not_check_our_token_at_once`,
`test_a_portal_that_cannot_check_our_token_keeps_its_connection`. An inbound webhook is not touched by this.

## Seen live, last: the address of a self-hosted portal is named by whoever asks it

A self-hosted portal tells the token server its address with each request that carries a token of our application, and
takes it from the `Host` of that request. Seen live, a request and then an exchange of the token:

| the request came to | `client_endpoint` after it |
|---|---|
| an address of the inner network, https or http | that address, with its scheme |
| a name of the inner network | that name |
| a public name that is not the portal's, with the token of an employee who is no administrator | that name |
| the portal's own address again | the portal's own address |

Later it turned out that no key is needed for it: whoever reaches the portal is enough. The code above believes that
address. What follows, the first seen, the rest read in the code at a792ad9:
1. somebody opens the portal by its inner address, and at the next exchange every connection of the application, others'
   too, asks to sign in again;
2. an employee names a server of their own, and the round sends it the fresh key of somebody else's connection;
3. that server says "not installed" or "yes, an administrator", and the portal's data is erased or its installation
   replaced.

Ruling: the application is closed to self-hosted portals by `bitrix24_app_self_hosted`, off by default: the frame and the
installation step say to connect by a webhook, before any exchange; an installation event is refused before anything is
sent to the portal. The cost: no application on such a portal until the setting is on, which the pages do not promise and
the Market does not deliver yet (`SUBSCRIPTION_REQUIRED`). Refused: taking the token server's address less often, since one
request is enough. To do before it is on: a key goes only to the address its own user opened the application at, a
self-hosted portal is its `member_id` together with its address, and the word of one address decides about that address
alone. A webhook has an address of its own that nothing of this changes, and in the cloud the vendor answers for every
name. Probes, red on a792ad9: `test_the_application_is_closed_to_a_self_hosted_portal_by_default`. Seen live at 394c232,
the setting off: the frame and the step answer 403 with the words about a webhook, both events of an installation are
refused, the journal of the portal's own web server has no request of ours, and an order by a webhook is written with its
products, note and task.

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
event loop), kept readings of several hostile sessions at once do: only catalogs have a limit for the whole process.

Catalogs (C2, C3). A catalog keeps its products and an index of their words, 32 MiB at most by our own count, which
comes out 1 to 35 % above tracemalloc; a cache keeps 48 MiB, all catalogs alive 224 MiB, and above 160 MiB one being
read is refused past 16 MiB. A laptop under load, Python 3.12:

| catalog | before | now |
|---|---|---|
| 5000 products, 4 synonyms: memory | not measured | 11 MiB (counted 12) |
| 5000 products, 20 synonyms: memory | not measured | 24 MiB (counted 26) |
| four catalogs of texts at their limits | 458 MiB | refused; two full caches held 67 MiB |
| 5000 products, 4 synonyms: one line of an order | 1.6 s | 0.01 s |
| 4900 products of 200 words: the longest line there is | 57 s | 0.08 to 0.10 s |

The event loop stood for 82 ms at most in three runs of whole orders of 150 lines over an ordinary catalog and two made
to be slow (the slowest took 23 s, in a thread). One earlier run, on a laptop twice overloaded, had one stop of 327 ms.

The matching gives what it gave: 120 made-up catalogs, the demo one and one like a customer's, 3450 lines, no
difference to the last digit of a score. Different on purpose: words of a product after its 200th are not compared.

## Ruling

- Ruling: the cloud goes through the guard too. One rule for wherever a key goes. Wrong if a cloud name ever
  resolves to a non-public address: that portal would be refused.
- Ruling: cloud names are not looked up at saving. A failing name server must refuse nobody. Price: none, the
  look on every connection stays.
- Ruling: a moved portal takes its installation along, not its connections. Price: people open the application
  once more.
- Ruling: "not installed" of a self-hosted address needs the token server. If every key is dead there as well, the
  address is believed. Price: a bought name plus keys dead for good can erase that portal's data.
- Ruling: whatever else the token server answers leaves the data where it is, until the next round. Price: data of a
  portal with a key we cannot open, or with a hundred dead ones, stays until the keys expire.
- Ruling: a name without an address and one leading inside read the same. Price: a less exact message.
- Ruling: the bounds apply to Odoo too: the same core, the same hole.
- Ruling: the sweep checks 4 connections at once, 45 s each: a check that refreshes tokens holds a database
  connection, and the pool is 10. The number is counted from the pool. Price: 500 connections that never answer
  take an hour and a half, 500 that do, two minutes.
- Ruling: an exchange of tokens once begun is not cancelled with its caller. amoCRM and Kommo spend the old key; that
  of Bitrix24 may be single-use: live, an old one was still taken four minutes later and after the new one had been
  used; for how long is not known. The code holds for both.
- Ruling: probes that waited for a refusal of a foreign `member_id` (an installation, its step, an update, an
  opening) are gone: the portal of the token goes on, and one probe over reading, installation, update and
  removal shows that nothing of the named portal is read out, changed, erased or asked.
- Ruling: a removal is looked for by the `member_id` it names, then by the application token when exactly one
  installation has it. No new right: the portal's own answer decides as before.
- Ruling: a portal has at most 100 pipelines for us, further ones are not offered. Odoo needs no such bound: each
  reading there is one answer, the number of requests is ours.
- Ruling: a body under an unknown `Content-Encoding` is read as not packed, as before the packet. Packed twice or a
  bare deflate stay refused, they were read before.
- Ruling: an article longer than 500 characters is none, not a cut one: two cut ones could match.
- Ruling: a line whose quantity or price is no number is an error (`BAD_ANSWER`), not a zero: sums are counted
  from it. An amount of a deal or a price of a product that is none stays "unknown". Price: one broken line hides
  the whole history of that client.
- Ruling: `dec` is shared with amoCRM and Zoho: a value that is no number is now "unknown" there too, where it
  used to raise.
- Ruling: nobody asks for the methods beforehand (`method.get`). It does not look at the action of
  `crm.item.*`, `crm.item.productrow.*`, `crm.timeline.comment.*` and `catalog.product.*`: an invented name gives
  true, true on a live portal. Price: a person learns of a missing module at the first write, not at connecting.
- Ruling: the words come with the code alone, in the cloud too. The page of a run does not know the portal, and a
  cloud one gives this answer only when it is true.
- Ruling: a product goes without its category when the portal cannot list sections, though it could make one.
  Price: a category missing on a portal nobody has seen.
- Ruling: a search of deals by a name (contract-check, mail-triage) and the page of routing rules still read "the
  CRM did not answer": they need the lists of deals, companies, contacts and stages alone, the oldest of the crm
  module. Price: on a portal without one of them the words send the person to wait, not to update.
- Ruling: the application on a self-hosted portal is not promised until it has been seen there (d5); the code and the
  messages of the errors stay. Reverting 86bbd9a brings the promise back. `b24_about` invites to install from the
  Market without naming a kind of portal, as on main: not changed.
- Ruling: `str(r["id"])` stays in `odoo.py`: the entrance has made it an integer already.
- Ruling: a catalog above its limit is refused, not cut and not read without being kept: a cut one would give wrong
  answers, one not kept would take the same memory. A voice note goes on without products and says why.
- Ruling: the ceiling of all catalogs is not divided among customers. A session costs nothing, so a share for each
  protects nobody. Price: whoever fills it keeps the others from reading a catalog for as long as theirs is read,
  five minutes at most a time; the process stays up.

## Methods, their modules and what is missing without them

The module is by the scope of the method's page. All 46 methods are there on a live portal with rest 26.0.0.
Whatever is not in the table fails with the name of the method and its module on the page of the run.

| method | module | without it, today |
|---|---|---|
| `batch`, `event.*`, `app.info`, `user.admin` | rest | no installation; the log says which event was not bound |
| `crm.deal.*`, `crm.company.*`, `crm.contact.*`, `crm.status.list`, `crm.duplicate.findbycomm` | crm | nothing works; the form says at connecting which module to update |
| `crm.requisite.list`, `.add`, `.preset.list` | crm | a search and a write with a tax number stop |
| `crm.requisite.preset.field.list` | crm | falls back to RQ_INN |
| `crm.category.list` | crm | falls back to the one default pipeline |
| `crm.timeline.comment.add` | crm | the deal is written, the file or note is not; the page names the method and the module |
| `crm.activity.todo.add` | crm | the deal is written, the task is not; the same words |
| `crm.item.productrow.add` | crm | products are not added to a deal by voice; the same words |
| `crm.measure.list` | crm | products without units |
| `crm.productsection.list` | crm | products without categories |
| `crm.currency.base.get` | crm | the base currency of `crm.currency.list`; without it the portal decides |
| `catalog.*` | catalog | products without stock, the page says which module to update |
| `user.get` | rest (or intranet) | no list of people to give a task to |

## Privacy policy

Not changed. No sentence of it becomes false. It does not say that for a self-hosted portal the token server
is asked before the data is erased, nor that the address of a moved portal is replaced: the owner's decision.

## Only a live portal can prove, in this order

Proven on a live self-hosted portal, by a792ad9: the whole way of an inbound webhook, refusals, products, stock and
purchases included. The list is of the application, with `bitrix24_app_self_hosted` on.

1. Installation from the Market: the step opens in the frame, `ONAPPINSTALL` comes, the installation counts.
2. What `DOMAIN`, `PROTOCOL` and `Origin` are, and that `client_endpoint` has the same name as `DOMAIN`.
3. The page opens in the frame with a session, and a solution writes a deal with a file, a note and a task.
4. A refresh of the token after an hour.
5. Products, units, sections, stock; `batch` of `crm.deal.productrows.get`.
6. An inbound webhook of the same portal connects: proven.
7. The words of task d on a portal that lacks a method: the live one has them all.
8. An update of the application, then its removal: `ONAPPUNINSTALL` comes and the data goes.
9. What the portal answers to a token of a removed application (`APPLICATION_NOT_FOUND` is from the
   documentation of the cloud).
10. A self-signed certificate and an address over http: the words in the form and in the frame.
11. A changed address with the same licence: the same `member_id`.
12. Which `member_id` the events of a portal registered anew carry: the portal sends none, the token server adds it.
    The code takes either.

## Doubts

- A deal is made by two calls, `crm.deal.add` and `crm.deal.productrows.set`, and the run remembers the deal only
  after both, as before the packet: should the second fail, a retry makes another deal. Both are as old as the
  REST of deals, so a portal with one and not the other is not expected; an outage between them is.
- Names of customers' servers have 16 threads, one for a name. More than 16 silent names at once still make the
  other portals and Odoo wait, 5 s, then a repeat; the database, the model and the token servers do not.
- Descriptions of a whole page of products vanish without a word when the page has over 150 thousand marks (50
  products with 3000 commas each): products come, their synonyms and packs do not. Known, not fixed (M4).
- A catalog above its limit is read up to that limit again for every voice note, with or without products in it.
- A portal registered anew at the same address may be another portal to the token server too: the old connection
  stops at its first refresh, the new one sees nothing of it (a probe). The installation of the old one, an address
  and a hash, stays: nobody can remove it, and an address alone must not.
- An exchange whose answer is lost on the way, or a process killed in it, may still leave a dead key; then the old
  address is believed, as with any dead key.
- An exchange whose new key the database would not take is a lost key, and a refusal of an old key marks a connection
  "sign in again" even if the person has just done so. Both as on main; the data stays, one more sign-in heals it.
- Of a self-hosted portal with a hundred connections or more, or with one key we cannot open, whose other keys are all
  `invalid_grant`, a removal is not found until the keys expire, 30 days. A removal the token server knows of
  (`NOT_INSTALLED`, seen live) is found with any number of keys.
- A portal with its own authorisation provider (an isolated network) does not work: its tokens are not from
  the token server.
