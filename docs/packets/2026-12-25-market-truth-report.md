# 2026-12-25 · market-truth: what the Bitrix24 Market asks for and what the pages promise: stage report

Status: the narrow check is passed with its findings fixed; no pull request yet
Branch: `market-truth`, from `origin/main` 109fa7b

## Design (written before the code)

- **a. Where the REST journal is taken.** Every request to a portal's REST goes through `Bitrix24.call`
  (`bitrix24.py:275`): installation and `event.bind` (`connectors.py:235-288`), the question whether the application is
  still there (`connectors.py:316`), a pasted webhook (`:340`), stored and demo connections, the bots (`:415`). `HttpCore.send`
  (`http.py:93`) repeats a request on 429/5xx and a lost network by itself, so a row per `call` would hide requests:
  the journal has a row **per HTTP request**. The adapter gets a plain callback `on_request(RestRequest)`; the package
  knows nothing of the platform. Cost of an error: a call that is not journalled breaks the Market's requirement, so a
  test walks all the ways to the portal. The token server is not the portal's REST and is not journalled.
- **a. What a row holds.** Time, portal, method, HTTP status, error code, milliseconds, for `batch` the nested method names.
  The code of an error is the portal's word, so it passes a pattern and is compared with the token and the webhook key;
  anything else becomes `other`. A lost network is the class of the exception, an answer without JSON is `no_json`.
- **a. Writing never slows a call.** The callback appends to a bounded queue in memory; one task writes it in bulk once a
  second, with a timeout. The database is down: rows wait, past 5 000 they are counted and dropped. Cost: a crash
  loses about a second of the journal. Shutdown writes the rest.
- **a. Table** `bitrix24_requests` (0017, additive). No foreign key and no column named `connection_id`: `_purge_rows`
  (`store.py:905`) deletes from every table with such a column, and the journal must outlive the removal of the
  application (3 days at least), going by its own age of 7 days. The policy says so in both languages.
- **a. Rollback.** The older code does not know the table and never reads the schema for it. `apps-deploy` takes the
  database back to the head of the older image with the newer one, so `downgrade` drops the table: a rollback loses the journal.
- **b. What is sealed in fact**: `crm_connections.secret`, `oauth_states.client`, `contract_runs`, `contract_standards`,
  `mail_runs`, `winback_scans` (`sealed`). Plain JSON: `orders_runs.result` (0004:38), `voice_runs.result` (0006:33), price
  and mail rules. The dump is a plain `pg_dump -Fc` (`apps-backup:17`): the sealed columns stay sealed in it, the rest is
  readable. The texts say exactly that.
- **c. The button** makes a deal (`engine.py:263`, `create_deal`): the texts say «сделка» / «deal», in Kommo's English
  «lead», its own word for a deal. One key more (`m_write_new_kommo`), so no text is glued from parts.
- **d. `Solution.crm`** (True by default, False for otp-guard). `/b24/app` lists only those, `/b24/go/` answers 404 for the
  rest, as for an unknown one. The home page keeps all.
- **e. Tax numbers.** Fields `RQ_INN`, `RQ_BIN`, `RQ_IIN` (crm-requisite-fields.md). The filter of `crm.requisite.list` has no
  documented OR, so the searches go in **one `batch`** (live today in `find_companies`): no extra request. `RQ_IIN` is taken
  too: a sole proprietor in Kazakhstan has an IIN and no BIN, and in the same batch it costs nothing.
- **e. Where to write.** `crm.requisite.preset.field.list` of the chosen preset, once per adapter: the one extra request.
  The preset tells the country, never the length. The limit of `RQ_BIN`/`RQ_IIN` is 12 characters
  (field-length-limits.md), so a longer number goes to `RQ_INN`.
- **e. Nothing here is checked live**, so every answer outside the documentation falls back to today's behaviour: no
  list of fields or none of ours in it, a refused search or write of the second field. A refusal is told from a busy
  portal: when the portal is busy and `RQ_INN` found nothing, the search fails as today instead of making a second company.
- **f. Default stays `noindex`.** `base.html` lifts it only when a page passes `seo`, made in one place (`web/seo.py`) from
  five conditions: production, status 200, no portal frame, the exact path of the page, a description. A solution opts in
  with `Solution.about`; empty (the default, otp) keeps it out. Cost of an error: a personal page in a search engine, so the
  probe walks all pages. `X-Robots-Tag: noindex` goes with every other answer: sample files have no meta tag.
- **f. robots.txt forbids nothing** (a robot must see the `noindex`); the sitemap is 404 anywhere but production.

## Tasks → commits

| Task | What | Commit |
|---|---|---|
| a | the journal of REST requests, migration 0017, the policy names it | fb9e035 (the tests start from an empty table: 62e9e4f) |
| b | the pages, the policy and both READMEs promise only the encryption there is | e5ed5bc (a test that asked for the old words: 11e4d28) |
| c | the mail button and descriptions say «deal» | d56385d |
| d | inside a portal only the solutions that work with a CRM | e8b198f |
| e | the BIN and the IIN of Kazakhstan | 7f9ae0a |
| f | search engines: the home page and five demos of production | d73937b (`html.escape` instead of `xml.sax`: 62e9e4f) |

## The narrow check (25.12, of 62e9e4f): no critical finding, three important ones, all fixed

| Finding | Fix | Commit | Red on 62e9e4f |
|---|---|---|---|
| the number in a found row was not compared: a portal that passes over the filter by `RQ_BIN` without an error gives its first companies, and the deal goes to a stranger | the searches read the field they filter by and take only rows that hold the number, `RQ_INN` too; the right company behind the first page is then «not found by this field» | 00c72c8 | `test_a_filter_passed_over_in_silence_finds_no_stranger` (3) |
| a limit met by one search inside a `batch` comes with HTTP 200, so nothing repeated it: the order failed at once, and `find_companies` failed though the mail had found the company | the searches left without an answer are asked again alone, twice at most, with the pause of the retry policy; `find_companies` keeps what another key found | ed8ec00 | `test_a_field_the_portal_was_busy_for_is_asked_again` (4), `test_a_field_busy_for_good_makes_no_second_company`, `test_a_busy_tax_field_does_not_hide_what_another_key_found` (2) |
| task d was open inside the frame: the logo leads home, where otp was still listed and opened | in a frame the home page lists the same solutions as the application page, and the routes of a solution without a CRM answer 404; outside a frame nothing changed | 50bb653 | `test_the_portal_offers_only_the_solutions_that_work_with_a_crm` |
| minor: the code of an error was compared with the fresh token only | compared with the token the refresh replaced as well | c6168d7 | `test_the_old_token_quoted_after_a_refresh_is_not_told` |

Left as it is: one Latin word (letters, digits and `_`, 60 at most) in the `error` of a portal passes for a code, a surname written in
Latin letters too. No page of the documentation puts a value there.

## Gate (local, the commands of `ci.yml`)

The full run and `docker compose` are of 62e9e4f, before the fixes of the narrow check. On the last commit of the code, 11e4d28:
ruff, ruff format, mypy, bandit (all clean) and the tests of the packages the fixes touch:

```
packages/crm, apps/mail-triage, apps/otp-guard    501 passed
packages/platform                                 359 passed
contract-check, the test corrected in 11e4d28     1 passed
```

On 62e9e4f:

```
ruff check .                     All checks passed!
ruff format --check .            202 files already formatted
mypy (the ci.yml list)           Success: no issues found in 158 source files
bandit -c pyproject.toml …       rc 0 (on d73937b it was 1: B406, xml.sax in seo.py; fixed in 62e9e4f)
pip-audit --strict               No known vulnerabilities found, 1 ignored (the one ci.yml ignores)
pytest --cov (Postgres 16)       1180 passed, 1 failed, 1 skipped, 25 deselected in 1437.11s; coverage 91 % (gate 90 %)
docker compose up -d --wait      rc 0 under its own project name, port 8040; /health 200 {"status":"ok"}; the six solutions; alembic 0017
gitleaks git --log-opts=--all    no leaks found (244 commits, up to d73937b)
```

The failure was ours: `contract-check … test_erase_now_leaves_a_tombstone_…` asked for the words about the nightly copy that task
b replaced; corrected in 11e4d28. The base commit 109fa7b on the same machine: 1110 passed, 1 skipped, 1 failed
(`order-to-deal … test_a_file_read_too_long_is_refused_and_counted`, a test of a time limit; the load average was 240).
Not run here: the CI's extra gitleaks rule with the hosts of the test accounts (they are secrets of the repository) and
the check of planted secrets; the CI of the pull request runs both.

**New tests, red on 109fa7b.** The base has no `RestRequest` and no `rest_journal`, so a plugin gave it empty names of
that kind: the tests fail in their own body, not in an import. 43 + 4 failed. One for each task:

```
a  FAILED packages/crm/tests/test_rest_requests.py::test_every_request_is_told_with_its_outline
b  FAILED packages/platform/tests/test_bitrix24_app.py::test_the_pages_promise_no_more_encryption_than_there_is
c  FAILED apps/mail-triage/tests/test_web.py::test_the_button_names_the_record_it_makes[ru-bitrix24-…]   (4 of 4)
d  FAILED packages/platform/tests/test_bitrix24_app.py::test_the_portal_offers_only_the_solutions_that_work_with_a_crm
e  FAILED packages/crm/tests/test_bitrix24_tax_numbers.py::test_a_company_is_found_by_the_number_in_any_tax_field[RQ_INN]
f  FAILED packages/platform/tests/test_seo.py::test_production_opens_the_home_page_and_five_demos
```

The tests of `test_rest_journal.py` cannot run on the base at all (no table). 13 of the new tests are green on the base and
must be: they hold the behaviour before the BIN (`RQ_INN` when a portal refuses or does not list its fields).

**Planted defects** (in a copy; each turns red what names it): the webhook's key passes as an error code →
`test_only_a_code_of_an_error_is_told`; a busy portal taken for a refusal → `test_a_busy_portal_is_not_a_refusal`; the preset
not asked → `test_the_number_goes_to_the_field_of_the_preset`; the journal kept for 2 days → `test_the_policy_names_…` and
`test_the_sweep_ends_…`; adapters made past the journal → `test_every_way_to_a_portal_…`; a framed page or the stand
indexed → `test_every_other_page_stays_out`; `/b24/go/` lets otp through → `test_the_portal_offers_only_…`.

**Migration** (a separate database, 50 connections, writes, installations and runs in it): 0016 → 0017 → 0016 → 0017, the
checksums of the four tables the same after every step; `downgrade` drops the table with its 1 000 rows. The code of
109fa7b on the schema 0017: its `test_bitrix24_app`, `test_web`, `test_store` 225 passed (its own `migrate` switched off).
An older image does not start on 0017 by itself (`Can't locate revision identified by '0017'`), as with every migration
here: `apps-deploy` runs `downgrade` with the newer image first. A rollback therefore loses the journal so far.

**Rights** (a local server over HTTP, `APP_ENV` prod and stand, and the tests):

| Address | prod | stand |
|---|---|---|
| `GET`, `HEAD /robots.txt` | 200, forbids nothing, names the sitemap | 200, no sitemap |
| `GET`, `HEAD /sitemap.xml` | 200, 12 addresses, the same for anybody, no cookie | 404 |
| `GET`, `HEAD /{lang}`, `/{lang}/{demo}` | 200, no `noindex` | 200, `noindex` |
| otp, connect, legal, `/b24/app`, 401, 404, a sample file | `noindex` | `noindex` |
| `GET /b24/go/{lang}/otp`, with a frame session, without, a stranger | 404 | 404 |
| `/ru/connections/{id}`, `/connections` without rights | 401 | 401 |

- The journal has no route: a marked row is on no address that answers GET (`test_the_journal_is_seen_nowhere_outside`).
- Secrets: a portal that quotes the whole request back (the token as the error *code*, the address and the body in the
  text, then as HTML) leaves neither token, address, key nor value in the table or in the log at DEBUG
  (`test_no_token_address_or_value_in_the_journal_or_the_log`).
- A removal of the application: connections, writes and the installation go as before, the journal's rows stay
  (`test_a_removal_leaves_the_journal_and_erases_the_rest`).

## Not proven live

**RQ_BIN not verified live.** No portal was asked, not even for its presets. Everything about `RQ_BIN` and `RQ_IIN` stands on
the documentation (github.com/bitrix-tools/b24-rest-docs, 25.12.2026):

| Answer in the tests | Page |
|---|---|
| rows of `crm.requisite.list`, its filter and select | `api-reference/crm/requisites/universal/crm-requisite-list.md` |
| the fields RQ_INN, RQ_BIN, RQ_IIN; `crm.requisite.add` | `…/universal/crm-requisite-fields.md`, `…/universal/crm-requisite-add.md` |
| their lengths, 15 and 12 | `api-reference/crm/field-length-limits.md` |
| `crm.requisite.preset.list`, «Unknown field definition» | `…/requisites/presets/crm-requisite-preset-list.md` |
| `crm.requisite.preset.field.list`: a list, an object after a deletion, its errors | `…/presets/fields/crm-requisite-preset-field-list.md` |
| `result_error` of a batch with `halt` 0 | `settings/how-to-call-rest-api/batch.md` |
| busy and system errors | `_includes/system-errors.md` |

Open until a probe: whether a portal outside Kazakhstan accepts a filter by `RQ_BIN`/`RQ_IIN` (if not, `RQ_INN` works as
before); which of the three fields the preset of a Kazakh portal has; whether `crm.requisite.add` keeps `RQ_BIN` with a
preset of another country or drops it without an error (the code cannot see a silent drop); the page calls
`crm.requisite.preset.field.list` DEPRECATED (no further development, still answers).

A probe for the day a portal is allowed, about 10 requests:

1. `crm.requisite.preset.list` with `select` ID, NAME, COUNTRY_ID; for each preset `crm.requisite.preset.field.list`: which of
   `RQ_INN`, `RQ_BIN`, `RQ_IIN` it has.
2. No Kazakh preset: `crm.requisite.preset.countries` for the id of Kazakhstan, `crm.requisite.preset.add` (ENTITY_TYPE_ID 8,
   that COUNTRY_ID, a name with `e2e`), `crm.requisite.preset.field.add` with `RQ_BIN`.
3. `crm.company.add` («E2E BIN …»), `crm.requisite.add` with that preset and `RQ_BIN` = 12 digits; `crm.requisite.get`: the value stayed.
4. The adapter: `find_company` and `find_companies` by that number give the company, `find_company` by its name with another
   number gives nothing; the journal shows one `batch` for the first search, no `result_error`.
5. Delete: `crm.company.delete`, the requisite with `crm.requisite.delete` if it is still there, `crm.requisite.preset.delete`;
   check that all are gone.

The ordinary live E2E of the pull request makes a company with an INN, so it sends the new batch and reads the fields of
the preset on the test portal: it proves that the INN still works there, not the BIN (a refused second field is
passed over in silence).

Also only tested, not seen live: the pages in a real search engine, the size of the journal under the load of production.

## Rulings

- Ruling: the journal is cut down, though the Market speaks of the logs of requests and answers themselves: parameters and
  answers hold the personal data of the portal's clients, and the token travels in the body; a copy of them for days would
  be a second store of customer data, which the policy denies. Cost: a moderator may ask for more; then the owner decides
  between bodies with values masked and a refusal.
- Ruling: the journal outlives the application and goes after 7 days by its age, and the policy says so instead of «all
  data within an hour»: the Market's own terms ask for both, 3 days of logs and deletion. Cost: a portal's address and
  the names of methods stay up to 7 days after a removal (and up to 14 more in the nightly copies).
- Ruling: a row per HTTP request, not per `call`: repeats after 503 or a new token are requests too. Cost: more rows.
- Ruling: rows wait in memory and are written once a second. Cost: a crash loses about a second of the journal, a database
  away for long loses what is over 5 000 rows (the log says how many).
- Ruling: the token server (`oauth.bitrix24.tech`) is not in the journal: it is not the portal's REST, and the brief names
  `Bitrix24.call`. Cost: a refused refresh is seen only by the status of the connection.
- Ruling: `RQ_IIN` is searched, compared and written like `RQ_BIN`: a sole proprietor in Kazakhstan has an IIN only, and it costs
  no request. Cost: one more command in the batch.
- Ruling: of a preset with both, a number of 12 digits goes to `RQ_BIN`, any other to `RQ_INN`; with `RQ_BIN` alone a number up to 12
  digits goes there. Cost: a Russian sole proprietor on a Kazakh portal lands in the BIN; the search finds him either way.
- Ruling: a second field that was *busy* (limit, server error) while no company is found by the number is asked again, twice
  at most (about 3 seconds); if it is still busy, `find_company` fails, and `find_companies` only when no other key found
  anything. Cost: a portal that answers a server error to `RQ_BIN` for ever makes no new companies by a tax number until it is
  seen in the journal; the other choice makes a second company at every busy minute.
- Ruling: the full pytest is not repeated on the last commit: the machine is overloaded (24 minutes a run) and needed for
  something else; the CI of the pull request runs it on that commit, and the stand is not deployed without it. Cost: a
  failure outside the packages above is seen in the pull request, not here.
- Ruling: the Bitrix24 recording of 09.11 stays as recorded; the test answers the new requests beside it by the documentation.
  Cost: the recording is to be made anew when a portal is allowed.
- Ruling: `/b24/go/` answers 404 for a hidden solution, as for an unknown one. Cost: none; `/{lang}/otp` opens by its address.
- Ruling: `X-Robots-Tag: noindex` on everything not indexed, not only the meta tag: files have no tag. Cost: none seen.
- Ruling: the sitemap is 404 on the stand; the link that starts an OAuth window has `rel="nofollow"`: a robot on the now open
  home page would create a window in the database at every visit. Cost: none.

## Found beside the task

- The policy said nothing of the Telegram bot's settings: the number of the chat, the language and the CRM (`voice_chats`)
  are never deleted. Now it does; a term for them is a separate task.
- Deal titles, company and contact names offered for a contract lie in plain `contract_runs.candidates` for 24 hours; the policy
  names the titles. To be sealed with the orders and voice notes, a separate task.
- A copy of the database off the server is kept for 30 days, the policy says 14: for the owner to decide, the text is not changed.
- «Lead» in the meaning of a responsible person stays in the English mail rules: `r_user`, `r_demo`, `m_route_none`
  (`alnuzum_mail/i18n.py`). «Owner» would read better beside Kommo's «lead».
- `HEAD` of the pages that are not indexed (otp, connect, `/b24/app`) is still 405, as before.

Metrics: about 75 tool calls; 12:32 to 13:36 on 25.12, of it about 50 minutes under a load average of 240 (the full run 24 minutes, the base 29).
