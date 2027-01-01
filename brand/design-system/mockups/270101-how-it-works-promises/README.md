# How it works: what you get and can count on

**Question:** the layout and the English words of `/how-it-works`, now that the page says what customers get and can count on, and no longer how the texts are collected. The address, the top row, the headline, "Who it's for", "Start here", the footer and the system's tokens stay. No new colour.

**Status:** decided (A, with the four tiles of B), the words are being read

**Link:** https://claude.ai/artifact/6EUbQBvxXNiFi1Luw35yMw (slug `2a5f5dfe-548d-468d-90d6-7450ba771d9e`)

## Options

- **A.** Four short answers (what, how often, in which form, how changes reach you), six promises in one `tile` panel, then one real change drawn as the ChangeHighlight card. (Recommended: the example shows the form of the data to a reader who does not read code.)
- **B.** The same, with four tiles (laws, versions, articles, changes) in place of the example.
- **C.** The order of the page of 2026-12-21 with new words: what we do, the four steps of a day, when a source breaks, what you can count on.

The page links to the coverage guide, which another session builds, and has no list of its own.

## What holds each promise

Checked in the code on 2027-01-01. A promise without a test or a metric is not on the page.

| Promise | Held by |
| --- | --- |
| Every source, once a day, weekends included | the schedules in `test_bwb_source_config.py`, `test_op_source_config.py` and `test_cellar_source_config.py`; the alert `law-collector: source stale` after 36 hours |
| One format for every source | the collectors' contract suite (`tests/collectors`) |
| A day that fails our checks is not published, and the last good data stays | `test_publish.py::test_a_run_that_is_not_publishable_writes_only_its_verdict`, `test_pipeline_acceptance.py` |
| Each change is sent on the day it is published | `test_dispatch.py::test_a_published_event_becomes_one_delivery_with_the_feeds_event`; the dispatcher runs every minute |
| We keep trying for about three days | `test_delivery.py::test_the_retry_schedule_spans_about_three_days_with_jitter` |
| A new version never replaces an old one; the law on any date we hold | `test_works.py::test_versions_list_every_version_with_its_four_kinds_of_date`, `::test_as_of_across_a_validity_boundary_returns_the_text_valid_on_each_side` |
| An address for each law and article that stays when the text changes | `test_works.py::test_one_provision_as_of_each_side_of_the_boundary`; unique (`work_id`, `path`) in `provision` |
| Official source and licence | `test_works.py::test_a_works_document_carries_the_work_version_provisions_and_provenance`, `test_api_provenance.py` |
| When each source was last updated, and if a day was held back | `test_api_meta.py::test_status_reports_the_latest_run_verdict_and_published_run`, `::test_each_verdict_has_a_client_facing_reason` |

Left out because the code does not hold them: "Nothing we publish is overwritten" (a correction changes a text in place), and "the day we find it" (a day that is held goes out when a person releases it, so the page says "the day we publish it").

The example is real: article 25 of the Besluit bijstandverlening zelfstandigen 2004 (BWBR0015711), from € 10.368,00 to € 10.712,00 on 2027-01-01.

## Decision

The owner picked **A with the four tiles of B added** on 2027-01-01: "no need to be concise on a landing page". The tiles say what the data holds, and the example after them shows it. The English words wait for his yes.

Settled by the owner on 2027-01-01: "and links to the original" comes off the page.

## Rounds

- **1, 2027-01-01:** options A, B and C in English. Fixed before showing: "once a day" and the date of the example stood on the page twice.
- **2, 2027-01-01:** "links to the original" is out. "What we cover" is out, for a link to the coverage guide. The footer is "Every text comes from an official source.", as on the front page. The layouts are the same.
- **3, 2027-01-01:** the four tiles are in A, between the promises and the example.
