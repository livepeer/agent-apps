# fal price sync

**For review:** Josh. **PRs:** livepeer/agent-apps#18 (this repo) and livepeer/simple-infra#1654.
**Rule it serves:** never underpay a host, never overcharge a user.

## Why

`caps.json` holds what each fal model costs us. The rest of the price table is generated from it. fal changes its prices without telling us:

- **fal raises a price:** every job on that model pays the host less than fal charges. The host loses money on each job until we notice.
- **fal cuts a price:** users keep paying the old, higher price.

Until now a person had to spot the change on fal's website and edit `caps.json` by hand. This automates the spotting, the arithmetic and the PRs. A person still reviews and merges every change.

## How it works

1. **Every day at 06:23 UTC**, a GitHub Actions workflow (`.github/workflows/fal-price-sync.yaml`) runs `prices/fal_sync.py`. For every active cap in `caps.json` it asks fal for:
   - the list price, from fal's pricing API (`api.fal.ai/v1/models/pricing`, needs a fal key);
   - the request schema, from fal's public OpenAPI page for the endpoint.
2. **It compares** each answer with the price fal gave last time, stored in `prices/inputs/fal-pricing.json`.
   - **Price unchanged:** nothing happens.
   - **Price changed:** the cap's cost moves by the same ratio as fal's price. That includes every tier rate (720p, 1080p, …) and the smallest and default call. Fixed fees and surcharges stay as they are. Amounts are rounded **up** to the micro-dollar, so rounding never pays a host below fal.
   - **Schema changed:** the stored copy in `prices/inputs/fal-input-schemas.json` is replaced.
   - **fal no longer sells the endpoint** (no price, and its schema page is 404): the cap gets a **"retire?"** note. A 404 on the schema page alone isn't enough; some live models have no public schema.
3. **It regenerates everything** in CI's order (`caps.py`, `build_rates.py`, `sync_prices.py`, `build_schemas.py`, `build_manifest.py`, `check_quotes.py --generate-sample`, `route_table.py`), then runs the price tests.
4. **It opens one PR** (label `fal-price-sync`). The PR description has a table per cap: fal's old → new price, our cost old → new, and the user price old → new with the % change. The user price is cost × (1 + 0.0476), the Agent's markup.
   - **The same drift the next day** only refreshes that PR.
   - **A new drift** opens a new PR and closes the old one as superseded.
   - **No drift any more** closes the open PR.
   - **The bot never merges and never force-pushes.**
5. **If fal raised a price**, the PR is titled `URGENT host underpaid: …` and labelled **`host underpaid: urgent`**. The run also opens an issue with that label (or comments on the open one), and posts to Discord if a webhook is set.
6. **After a person merges**, the existing "Publish agent apps" workflow builds the images. A second new workflow (`.github/workflows/agent-apps-lock-bump.yaml`) then opens a **simple-infra PR** that moves `agent-fleet/agent-apps.lock.json` to the new commit. Before writing the lock, simple-infra's `agent_apps_lock_bump.py` checks that:
   - the commit is on agent-apps `main`;
   - it is newer than the current lock;
   - every file in `prices/MANIFEST.json` matches its hash.
7. **Merging the simple-infra PR deploys staging:** fal-app, tool-app, tool-ffmpeg and sdk-service are rebuilt from the new lock. **Prod** gets it only through the normal v2 · 3 promote, after the staging scorecard and the owner's go.

```
fal changes a price
  → next morning: agent-apps PR (urgent if it's a rise)
  → merge → images published
  → simple-infra lock-bump PR
  → merge → staging
  → scorecard + go → v2 · 3 → prod
```

## The first run is different

The first run has no previous fal prices to compare against, so it treats fal's answer as a baseline:

- **Set to fal's price directly:** a cap billed in fal's own unit, with no tiers, whose `cost_basis` is `provider_published`.
- **Listed under "Needs a person", not rewritten:** a tiered cap, a cap billed in a different unit (fal per video, we per second), and an unverified basis. These are marked "host underpaid" when fal's price is above all our rates.

After the baseline, every later change moves by fal's ratio, whatever the unit.

## Keeping a price that isn't fal's

If a cap's price is deliberately not fal's list price (a negotiated rate, a known fal error), add it under `hold` in `prices/inputs/fal-pricing.json`:

```json
"hold": { "some-cap": "negotiated rate with the provider, 2026-12" }
```

The sync then reports changes for that cap but never rewrites it.

## Things to know

- **Some tests hard-code today's prices** (`prices/test_check_quotes.py`, e.g. veo-t2v). A sync that moves one of those caps opens with red CI, and the PR body shows the failing test. Update the pinned number on the PR branch, then merge. A follow-up will make the sync update these by itself.
- **A first-time schema is not added automatically.** It can change how a cap is priced. The PR notes it; add it with `python prices/add_cap.py <cap> <endpoint> --refresh-schema`.
- **fal's unit names are mapped by guess** (`FAL_UNITS` in `fal_sync.py`) until the first real run shows them. A wrong guess only sends a cap to "Needs a person" on the first run; it never causes a wrong rewrite.
- **Running it locally**, with your own key in your shell, prints the report and writes nothing:
  ```bash
  FAL_KEY=... python prices/fal_sync.py --dry-run
  ```

## Setup to-do for Josh

**Before merging**
- [ ] Review agent-apps#18 (`prices/fal_sync.py`, the two workflows, `.github/scripts/bot_pr.py`) and simple-infra#1654 (`agent-fleet/agent_apps_lock_bump.py`).
- [ ] Merge order: agent-apps#15 first (#18 is stacked on it; Claude points #18 at `main` once #15 is in), and simple-infra #1646 + #1647 (the lock). Then simple-infra#1654 (adds a script only, deploys nothing), then agent-apps#18.

**Secrets** (agent-apps → Settings → Secrets and variables → Actions)
- [ ] **`FAL_KEY`**: a fal API key. Any key works; the pricing API needs no special permission.
- [ ] **`FLEET_BOT_TOKEN`**: a fine-grained GitHub token (or a GitHub App token) with:
  - `livepeer/agent-apps`: Contents, Pull requests, Issues: read and write;
  - `livepeer/simple-infra`: Contents, Pull requests: read and write.

  The workflow's own `GITHUB_TOKEN` can't be used: PRs it opens don't run CI, and it can't reach simple-infra.
- [ ] **`PRICE_SYNC_DISCORD_WEBHOOK`** (optional): the Discord channel webhook for urgent alerts.
- [ ] Note who owns the token and when it expires, and set a reminder to renew it. If it expires, the sync and lock-bump stop opening PRs.

**First run**
- [ ] Actions → **fal price sync** → Run workflow with `dry_run` ticked. Read the report in the run summary, and check fal's unit names look right.
- [ ] Run it again with `dry_run` unticked. This opens the baseline PR.
- [ ] Review the baseline PR, especially "Needs a person" and "retire?". Fix those rows by hand on the PR branch, or add caps to `hold`. Then merge.
- [ ] Actions → **agent-apps lock bump** → Run workflow with `dry_run` ticked, to check the simple-infra PR body it would open. After the next publish on `main`, it runs by itself.

**Day to day**
- [ ] Watch for PRs labelled `fal-price-sync`. Treat **`host underpaid: urgent`** as same-day work: merge it, merge the lock-bump PR it leads to, score staging, and promote.
- [ ] Decide who gets the issue and Discord alerts.
