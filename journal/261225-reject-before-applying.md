# A run rejected on its own statistics is no longer applied

> Purpose: record why a rejected run used to write all its documents, how issue #82 stops that, and what changed for the reader of a verdict.

## 1. What happened

`publish_run` applied every staged document in a savepoint, asked for the verdict, and rolled back unless the run was publishable. A rollback does not take the disk writes back. Four gazette runs quarantined for an undeclared schema version wrote about 73 GB for nothing.

## 2. What was decided

- **Ask first.** The first three rules (blocked, did not complete, health checks) read only the run's statistics and the baseline. `HealthEvaluator.screen` judges them before anything is applied.
- **Screening can only reject.** Any other answer, or an error, quarantines the run.
- **One set of rules.** `screen` and `assess` call the same function for rules 1 to 3, so the order and the reasons are the same.
- **Held runs are still applied and rolled back.** Their change summary is what the owner reviews before `lawc release`.
- **The type checker guards it.** `RunScreening` has no `changes`, so a rule that needs the summary cannot be screened by mistake.

## 3. What looks different

- A rejected run's `stats["publish"]` has `computed: false`, and its counts are 0 because they are not known.
- The `lawc_health_run_changes` series disappears while a source's latest run is one of these.
- A run that is rejected by rules 1 to 3 and also has an item that cannot be applied now shows the rule's verdict and reason. Before, it was always `quarantined` with the item's error, even when the source had blocked the run.

## 4. How it was checked

- The tests read the size of the `provision_version` table: 0 bytes after a rejected run, for each check.
- An independent review ran 30,000 generated runs through the old rules and the new ones. Verdict, reason, causes and triage were the same.
- The same review found that a provider raising when called, before it is awaited, left the run without a verdict. No provider did that; it is fixed and tested.
