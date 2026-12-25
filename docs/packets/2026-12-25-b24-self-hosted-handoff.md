# Packet "b24-self-hosted": handoff

Branch `b24-self-hosted`, everything committed and pushed, no pull request, no locks. Written because the context of the executor ran out, not
because something is stuck. The report beside this file has the decisions, the numbers and the table of methods.

## Left: task d, methods a self-hosted portal may lack

Nothing of it is written. The design:

1. `Bitrix24._parse` (`packages/crm/src/alnuzum_crm/bitrix24.py`): for `ERROR_METHOD_NOT_FOUND` give
   `CrmUnsupported` the code `lacks:<method>`, the method being our own name, never the portal's text. It fits
   into the 40 characters the solutions cut a code to and passes through `crm_error` into the run, the journal of
   writes and the notice of the connection page without a change there. `win-back` maps `CrmUnsupported` to
   "unsupported" (`service.py`, `crm_error`): let the new code through.
2. A module by method: `catalog.*` is catalog, `crm.*` crm, the rest rest.
3. `Bitrix24.lacking()`: one `_batch` of `method.get` for the methods the solutions use (all optional, so an error
   of one is "unknown"); a method is missing only when `isExisting` is false; `None` when nothing was learnt. It
   cannot tell for `crm.item.*`: that one is caught by point 1.
4. Ask it only for a self-hosted portal (`is_cloud`), once per connection: in `link_bitrix24` after `account()`,
   and in `app_page` when the frame's session has no connection yet. Keep the answer in `meta["lacks"]` (a list,
   `None` for "asked, not learnt") and carry it over when the application is opened again. A short timeout, no
   repeats, never a refusal.
5. Say it: on the connection page and on the application page (which modules to update, Marketplace > platform
   update, and to connect again afterwards), and on the pages of the five solutions next to `n_failed` when the
   run's error starts with `lacks:`. A template filter in the platform is enough for all of them.
6. Cheap fallbacks: no units without `crm.measure.list`, no categories without `crm.productsection.list`, the
   portal's own currency without `crm.currency.base.get`.
7. A probe that is red now: a portal without `crm.activity.todo.add` writes the deal and the page names the
   method and the module.

## Then

- The full run with coverage (CI does it in the pull request), and the older suites of the solutions after
  97d4190: mail-triage,
  voice-to-crm, contract-check and the web suites of order-to-deal and win-back were not run on it.
- The narrow check of the packet: access, somebody else's address, erasing of data.
- The live portal, by the list in the report.

## First step of the successor

Point 1 of the design above with its probe (a portal without `crm.activity.todo.add`).

## Known already

- `Bitrix24._items` and `odoo._items` are the only ways a row comes in: a new method reads through them, and
  `test_any_answer.py` fails until it is named there.
- Tests need a Postgres in `DATABASE_URL`; self-hosted names of the tests are under `example.com`, answered by the
  fixture `names` of `test_bitrix24_box.py`.
