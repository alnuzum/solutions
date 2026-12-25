# 2026-12-25 · market-truth: what the Bitrix24 Market asks for and what the pages promise: stage report

Status: in progress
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
