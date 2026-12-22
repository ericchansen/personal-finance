# Spender and need/want labels

`labeling` tags each spending row with whose spending it is: a native Wealthfolio event of
type **Spender**. Need or want is the category's budget group (Personal and Giving count as
Want). It never edits activity rows. After each daily sync, `python -m labeling apply` writes
account defaults, merchant labels, and model guesses above the threshold. Edits made in
Wealthfolio win. An account default, named cardmember, or model guess can fill a blank but
cannot replace a different existing spender: `apply --dry-run` counts these as `conflicts`
for review. The payer is evidence, not proof of who benefited.

## Labeler

### Finance review

After the first real sync and label setup, install or update **Finance review** on the
Windows Docker host from the checkout:

```powershell
pwsh deploy/install-review.ps1 -DataDir "<your-finance-data>"
```

The installer starts **only** the `review` Compose service and updates Start and desktop
shortcuts. Open either shortcut; close old host-Python tabs when convenient. No host Python
server, login item or scheduled task is installed. Closing the browser does not stop review.
If Docker Desktop is off, the shortcut explains how to open it yourself. If only Wealthfolio
is unavailable, the saved monitor still works and editing is paused.

The service publishes only `http://127.0.0.1:8089` (`REVIEW_PORT` changes the port). Visiting
the address without signing in reveals no private data. The local Docker launcher issues a
one-use invitation valid for one minute. The browser exchanges it for a tab session, removes
the fragment from history and keeps the session out of URLs. Reopen the shortcut after closing
a tab, a service restart, or the 12-hour session limit. Do not share invitations. Service
health measures review availability, **not** ledger freshness or reconciliation.

Read the last actual import, expand warnings, or open **Review purchases** for up to five recent
rows. Bank, posting account, masked ending and distinct transaction details precede the choices.
The source is not proof of the beneficiary or the destination of a payment. Choose a beneficiary,
a category, or both in either order, then **Save & next**. Choices are editable drafts until
saved; **Skip for now** discards the draft. A suggested value is never selected on your behalf.
A previously saved beneficiary stays set when you add just a missing category. **Undo** reverses
the fields saved in that action, not the earlier decision. If a connection fails between native
writes, the card identifies the confirmed field and lets you reload or undo; it does not blindly
repeat the save. Full spending labeler retains the existing keyboard workflow.

The card uses explicit, local controls rather than a chat or inference request: see Google's
[PAIR feedback and control guidance](https://pair.withgoogle.com/guidebook/chapters/feedback-control),
[Cloud UX guidance on user control](https://cloud.google.com/blog/products/ai-machine-learning/how-to-build-a-genai-application),
and the [task-specific controls described by A2UI](https://developers.googleblog.com/en/build-generative-ui-apps-with-a2ui-copilotkit-agents/).

Only the existing labels and shared write-lock/maintenance directories are writable. Source
snapshots, the mapping, the actual run report and the configured CSV/OFX inputs are read-only.
There is no database, Docker socket, Compose secrets file or SimpleFIN credential mount.
The installer writes the exact supplemental file binds to `<data>/review/compose.mounts.json`;
rerun it after adding inputs or replacing a file bind by rename. The `review` profile keeps
unconfigured stacks usable. An older sync worker still writes its crash marker under
`simplefin`; a late/missed run remains visible, but its explicit crash marker becomes visible
to the isolated review container after the next normal worker upgrade.

On other Docker hosts, enable the same `review` profile after setup. Mount any configured
`descriptionFiles`/`cardmembers` as read-only files at their `/finance`-relative paths using
a private Compose override. Allow the review UID/GID (default `1000:1000`, configurable with
`REVIEW_UID`/`REVIEW_GID`) to write labels and the shared lock. Keep the two writable directories
accessible to the sync worker as well. On an existing root-owned lock directory, grant the
review group write access on **that directory only** and use the sticky bit so it cannot
remove another owner's files. Do not recursively change the data tree or grant world write.
Use `docker compose ... up -d --no-deps --build review`,
then open the invitation printed **locally** by `docker exec wealthfolio-review python -m labeling.service open`.
No Docker daemon API or Docker socket is exposed to review; it calls only the fixed `wealthfolio:8088`
peer on the existing Compose network, using the existing local API password and allowed loopback origin.

### Canvas

Ask the agent to open the **Spending labeler** canvas (`spending-labeler`, input
`{"dataDir": "<your-finance-data>"}`). It writes through the API under the shared write lock,
after a native backup.

| Key | Action |
|---|---|
| Spender letter (from config) | Label the highlighted row; with **Shift**, the whole merchant, past and future |
| **Enter** | Accept the guess |
| **C** / **N** / **W** | Pick a category, or a Need or Want category with a suggested built-in one pre-selected (**Enter** accepts it; **Shift**: native rule for the merchant) |
| **'** · **U** · **↑↓** | Note · undo · move between rows |
| **→**/**Space** · **←** | Next card (asks once if the card is incomplete) · previous card |
| **M** · **Shift+M** | Rename the merchant (an existing name merges; blank resets) · rename only this row's raw name, to split it out |
| **O** · **Tab** · **R** · **Esc** | Cycle the queue order (remembered) · next view (**Shift+Tab** back) · re-read Wealthfolio · close a picker or box |

**Predictions** lists every unlabeled row with the model's guess and confidence. Sort by any
column and filter; **Enter** accepts a guess, and **Space** then **A** accepts the selected rows.
**Audit** filters labels by source and confidence; **H** shows a row's history.

**Rules** lists every rule: Wealthfolio's category rules (including presets), which Wealthfolio applies on
import, and the labeler's merchant spender labels and names, applied after each daily sync. Each card lists
the rules for its merchant. **X** twice removes one; a removed Wealthfolio rule can be restored with **U**.

A card stays on screen after labeling. It is complete when every row has a spender and a category
(which gives need or want); a merchant labeled by hand stays queued until it has both.

## Private files (`<data>/labels/`)

`config.json` (spenders and keys, threshold, account defaults, cardmember files,
check accounts, `deferMerchants` regexes that move merchants to the end of the queue,
`descriptionFiles` exports that supply descriptions for rows with empty notes and, with a `merchant`
column, rename suggestions),
`ledger.jsonl` (append-only reasons and history, including merchant names), `applied.json`, `model.json`,
`eval-<version>.json`, and the local model's `llm-proposals.jsonl` and `llm-eval-<model>.json`.
`python -m labeling status` includes a rolling 30-day check on nonzero, date-filtered visible spending
transactions (not all-time event totals). It reports category and spender event coverage by row and
share of gross visible spending (absolute amounts, including refunds; not combined across currencies).
Explicit matching decisions are separate from payer/account defaults. Coverage is not precision;
use a blind household check set to assess whose spending the events really represent.

## Local-model categories

`python -m labeling llm` asks a local [Ollama](https://ollama.com) model for each uncategorized merchant's
category. The idea is TypeSafe's Jev (a typed choice plus its probability), but nothing leaves the machine:
the client accepts only loopback URLs and refuses cloud models. The model sees the merchant's descriptions,
payees, MCC, row count, typical amount, and account and activity types. It never sees dates, account names,
or existing categories. Its JSON schema lists only Need and Want categories plus `none`, so transfers, card
payments, and mixed merchants get `none`. Merchants with transfer rows are not asked at all. The answer
carries a confidence: the model's own probability of the category it wrote, from token log probabilities,
when the runner returns them for the whole reply. Otherwise it's the confidence the model reports.
Calibration happens per model. Answers are appended to `llm-proposals.jsonl` and reused until the
merchant, model, or prompt changes.

1. When the GPU is free, run `python -m labeling llm --eval [--model qwen3.8:27b]`. It asks about merchants
   whose rows all share one category (hand-set ones first) and fits a calibration. It scores accuracy,
   calibration, coverage, and precision on merchants held out from that fit, then writes
   `llm-eval-<model>.json` with the lowest threshold whose held-out precision is at least 0.95 on at least
   30 labeler-confirmed merchants (or none). Wealthfolio also calls third-party API writes `manual`;
   only a matching last row decision in the interactive labeler's ledger counts as human-confirmed.
   Other manual/API assignments and rule-set categories are scored separately but never certify a
   threshold; evaluations made before this provenance check cannot authorize writes. The merchants still
   uncategorized are the hard ones. So until enough merchants are categorized by hand, nothing is
   applied automatically.
2. Run `python -m labeling llm` to propose categories for uncategorized merchants, largest dollars first
   (`--limit` caps a run).
3. Run `python -m labeling llm --apply --dry-run` to list what would be written, then `--apply`. Only
   proposals at or above the evaluated threshold are written, and only for merchants with no category
   on any row. Each becomes a native rule named `LLM: <key>`, recorded in the ledger as **Local LLM**
   with the model, confidence, and rationale. It takes a native backup first, then holds the write lock
   for one batch of 50 at a time. It refuses to run during the daily sync (05:45–06:30). `--undo`
   reverts the last batch.

With **N** or **W**, the labeler pre-selects the local model's category when the merchant has no category
yet. The hint shows the model, its calibrated confidence, and its rationale.

## Threshold

Label about 100 rows in the **Check set** tab by who benefited, not whose card was used.
It hides existing labels, defaults, and predictions until you answer. Reviewed check rows
never re-enter training, even when new imports rotate the sample. Then try `threshold` values in `config.json` with
`python -m labeling apply --dry-run` and keep the lowest whose `checkSet.precisionAtThreshold` is at least 0.95. Until the check set has
`minCheckLabels` (default 30) confident labels at that precision, no prediction is applied automatically.