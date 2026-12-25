# Packet "voice-speed": report

Branch `voice-speed` from a733f00 (`b24-self-hosted`), merged as #59; live numbers are in "Live, after the merge". The
others are from a portal in memory (`alnuzum_crm.testing.MemoryPortal`) that answers in
0.11 s, the real limiter, 1 s for the speech and 2.5 s for the model. The old code gives there what production
gave: two notes at once took 54 s and 104 requests, on production 55 and 57 s.

## A note, before and after (200 products, one pipeline, a deal named in three ways)

| step | requests before | s before | requests after | s after |
|---|---|---|---|---|
| catalog, cold | 11 | 5.1 | 5 | 0.6 |
| stages (2), model (2.5 s), search of the deal | 2 + 39 | 22.6 | 2 + 3 | 3.1 |
| **whole note, cold** | **52** | **28.8** | **10** | **4.7** |
| **whole note, catalog kept** | 41 | 23.0 | 5 | 4.1 |
| misheard name, cold (searched by words too) | 42 | 23.9 | 11 | 4.8 |
| two notes at once, cold | 104 | 53.8 | 20 | 5.5 and 6.1 |
| 1000 products, cold | 84 | not run | 18 | 6.5 |

If a list inside a batch takes as long as a request of its own (0.11 s, the worst guess), a note takes 7.7 s
cold and 6.4 s warm, with a misheard name 8.2 and 6.9 s. By commit, cold: 28.8 -> 10.7 (search) -> 5.5 (burst)
-> 4.7 s (catalog). The catalog alone with the burst, page by page and in batches: 200 products 1.2 and 0.6 s,
400: 4.6 and 0.8, 1000: 16.6 and 1.6, 5000: 96.6 and 21.6.

## The same result

- `find_deals` and `find_candidates` of a733f00 and of this branch, run on 400 random portals: the output is the
  same byte for byte (4940 deals found, 306 notes with candidates; 36 480 requests against 5 999).
- In the suite: 60 random portals against the old search kept in `test_deal_search.py`, further pages included.
  Six defects were put in: five turn the probes red, the sixth only reorders the ids of one filter.
- The recorded live run of Bitrix24 replays: a command of a batch takes the request recorded then.
- `test_speed.py` is red on a733f00: 41 requests where 6 are allowed.

## The limit, by the documentation (limits.md of bitrix-tools/b24-rest-docs)

A leaky bucket: a request adds one, two run out a second, over 50 the answer is 503 `QUERY_LIMIT_EXCEEDED`;
250 and five on the Enterprise plan. It is counted for each pair of source address and portal: applications
behind one address share it, integrations of the customer elsewhere have their own. A `batch` is one request.
A self-hosted portal has limits its owner sets, some are off by default.

## Ruling

- Ruling: the burst is 10 of 50, for every plan: the stand, production and a deployment share an address.
- Ruling: 25 lists in a batch, not 50. The portal reads them one after another within our 30 s of waiting.
- Ruling: the catalog is batched though the demo gains 0.6 s, less than the second asked for: from some 400
  products on a cold note would not fit into 10 s. It is a commit of its own and can be left out.
- Ruling: a search the portal was too busy for inside a batch is asked again twice; a request alone, four times.
- Ruling: names of all companies found are read; before, those after the first 50 stayed empty (limit over 16).

## Other places and other CRMs

- contract-check and mail-triage search one name at a time, not in a loop: 5-8 requests became 1-3 by itself.
- Requests of a note by the code, not measured; a name said in both alphabets is no longer searched twice, so
  four spellings instead of six. amoCRM and Kommo: 4 and 3-7 a spelling, 16-32 in all (22-46 before), 7 a second.
  Zoho: 2 and 3-13 a spelling, 14-54 (20-80), 10 a second. Odoo: about 7 and 3 a spelling, 19 (25), 10 a second.
- Stages take a request for each pipeline: ten pipelines add a second. Not changed.

## Live, after the merge

Pull request #59. The demo portal of Bitrix24 (cloud), two notes at once by the form of the page, ru-02 and uz-02:

| | s | requests | refused |
|---|---|---|---|
| stand, before | 56.4 and 51.9 | 110 | 0 |
| stand, after | 6.4 and 7.4 | 20 (10 of them batches, 0.24 s each) | 0 |
| stand, after, catalog kept | 4.9 | 5 | 0 |
| production, after | 5.9 and 7.3 | 20 | 0 |
| production, the Telegram bot, one after another | 6.1 and 8.5 | | |

The deal and the changes are the same in every run, and right. So `start` and `result_next` inside a batch and the filter
of `catalog.product.list` as text work on a live portal; its lists inside a batch take less than a request of their own.

## Not checked

- How long 25 searches take in one request on a large portal: the demo one is small. A live portal with more than 200
  products.
- The full suite and coverage: CI. Run here: `packages/crm`, voice-to-crm, contract-check, mail-triage (833
  passed), the Bitrix24 application of the platform, the catalog of order-to-deal; ruff, mypy, bandit as in CI.
