# Usage Report — design

**Date:** 2026-12-04
**Status:** approved (user: "làm cho hoàn chỉnh luôn")
**Feature:** Per-consumer usage report broken down by source IP and by model,
over a custom date range, as a presentation-grade dashboard inside the Model
Portal, with selectable grouping, CSV export and print/PDF.

> **Shipped (v1.7.17) — reframed to cost-avoidance / ROI.** Per later direction,
> the report's headline is **"Estimated cost avoided" (USD)**: the on-prem token
> volume priced against a commercial API, for an IT Director / CFO audience. Adds
> an **editable provider list** (budget-tier defaults matching the self-hosted
> open models), a **provider comparison table**, a **cost-avoided-per-day** chart,
> and a **standalone HTML report** export. Currency is USD only (no FX/VND).

## Intent & why

Management ("sếp") needs one page that answers, for any chosen period:
- **Chargeback** — how many tokens each project (consumer) consumed, to allocate
  GPU cost.
- **Access audit** — which project called from which source IP (spot shared keys
  / unexpected IPs).
- **Capacity** — which models are hit hardest, which projects are heaviest.
- **Overview** — a quick operational read.

The report must be pivotable on demand ("gộp theo tùy chọn"): the viewer chooses
how to group — Project, IP, Model, or any combination/order — without separate
reports.

## Goals

- Breakdown at finest grain **consumer × IP × model**, summable to any coarser
  grouping client-side.
- **Custom date range** (from/to), not just fixed windows.
- Metrics per cell: requests, 5xx errors, tokens (total / prompt / completion),
  ingress/egress bytes.
- A daily **trend** over the period.
- **CSV** export (exactly what is currently grouped/filtered) and **print/PDF**
  (clean layout for a report binder).
- Presentation quality: designed with the `ui-ux-pro-max` skill; matches the
  portal's existing token system and dark mode.

## Non-goals / anti-goals

- No new per-request capture at the gateway — all three dimensions + tokens are
  **already** in the Kong file-log (`client_ip`, `consumer.username`,
  `service.name`, `tokens_total/prompt/completion`, `started_at`).
- Not a real-time stream (the Requests tab already does live tailing).
- No external DB / time-series store; no Grafana dependency for this page.
- Not changing token accounting or any gateway plugin.

## Constraints (from the current system)

- The full-dimension source is `/kong-reqlog/requests.log` — **one rolling file**
  capped by logrotate at `size 10M / rotate 3` → only *recent* traffic. A custom
  historical range needs real retention.
- The 90-day `access-*.jsonl` audit log has **no** consumer/model/tokens → unusable here.
- Prometheus has long history but **no client IP** → cannot do the IP breakdown.
- `kong-usermgmt` already mounts the whole `./data` as `/data`, so the request
  logs are readable at `/data/reqlog/` — **no compose volume change needed**.
- file-log plugin runs with `reopen=true`, so `copytruncate` rotation is safe
  (Kong reopens the truncated file on next write).
- Project runs in Vietnam time (UTC+7, no DST); audit bucketing already uses a
  fixed `_VN_TZ`. Day bucketing here reuses the same convention. Entry timestamps
  stay epoch-ms (`started_at`), filtering is exact on those, not on filenames.

## Approaches considered

- **A — backend aggregates dated request logs on demand (CHOSEN).** Extend the
  existing logrotate to keep 90 daily dated files; a new admin-gated Flask
  endpoint in usermgmt reads the files overlapping the range, filters by
  `started_at`, and returns compact aggregated rows. Reuses the established
  rotation/retention pattern; exact; all dimensions; ships fast.
- **B — nightly pre-aggregated daily rollup.** Compute per-day summaries at
  rotation time, report just sums them. Faster at large scale, but more upfront
  work and a second code path for "today". B is a strict superset of A's data
  model, so it can be added later without rework if query latency ever bites.
  Rejected for v1 (internal traffic is modest).
- **C — Prometheus/Grafana for history.** Rejected: no per-IP dimension.

Selectable grouping is a **UI pivot** over A's finest-grain rows; it does not
affect the A/B choice.

## How it gets built (decided)

### 1. Retention — `deploy/logrotate-kong-requests`
Change to daily dated retention:
```
__REQLOG__ {
    daily
    rotate 90
    dateext
    missingok
    notifempty
    compress
    delaycompress
    copytruncate
}
```
Yields `requests.log` (today) + `requests.log-YYYYMMDD` (yesterday, plain) +
`requests.log-YYYYMMDD.gz` (older). Host cron.daily drives it; `pca-deploy.sh`
already installs this file (template `__REQLOG__`). No Kong restart.

### 2. Backend — `usermgmt/report.py` (new blueprint)
- `GET /report/api?from=<ms|date>&to=<ms|date>` — admin-gated (`require_admin`).
- Resolve range to [from_ms, to_ms). Pick candidate files: `requests.log` plus
  `requests.log-*` whose dated name falls within [from−1d, to+1d] (coarse
  prefilter; correctness comes from the per-line `started_at` filter). Read
  plain and `.gz` (stdlib `gzip`).
- Aggregate to a dict keyed `(consumer, ip, model, vn_day)` →
  `{req, err(5xx), tok_total, tok_prompt, tok_completion, ingress, egress}`.
  Unauthenticated rows (no consumer) keep `consumer=""` and render as
  "(unauthenticated)".
- Guards: cap total scanned lines and returned rows (constants); if the row cap
  is hit, drop the `vn_day` dimension and set `meta.daily_collapsed=true` so the
  trend chart hides but totals stay correct. Report `meta.earliest_retained`
  (min started_at seen) so the UI can warn when the range predates retention.
- Response: `{ meta:{from,to,generated_at,earliest_retained,daily_collapsed,
  rows_scanned}, rows:[{consumer,ip,model,day,req,err,tok_total,tok_prompt,
  tok_completion,ingress,egress}] }`.
- Register blueprint in `app.py`. Add `reqlog_dir` to `config.py`
  (`REQLOG_DIR`, default `/data/reqlog`).
- Emit a `report.view` audit entry on query (first page), mirroring `audit.view`.

### 3. nginx — `nginx/default.conf`
Add, mirroring `/logs/`:
```
location /report/ {
    auth_request /_auth_check_admin;
    error_page 401 = @login_redirect;
    error_page 403 = @forbidden_page;
    proxy_pass http://kong-usermgmt:5000/report/;
    ...
}
```
Portal computes the base like the others (`/report` vs `/aigw/report`).

### 4. Portal — `portal/portal.html` (new "Report" tab)
- Nav item + `#tab-report` section, reusing existing CSS tokens, `.pill`,
  `stat()`, `fmtBytes()`, `esc()`, tab switch in `showTab`.
- Controls: date range (from/to `<input type=date>`, default last 30 days) with
  quick presets (Today / 7d / 30d / This month / Last month); **Group by** chips
  (Project / IP / Model) that toggle and reorder to set pivot nesting; filters
  (Project / IP / Model dropdowns); text filter.
- KPI tiles: Total tokens, Requests, Active projects, IPs, Models, 5xx.
- Daily **trend** (tokens/day) — lightweight inline SVG/canvas, part of the
  design system (no heavy chart lib; honour dark mode + reduced motion).
- **Pivot table**: nested group rows per the chip order, each with the metric
  columns, expandable; a totals row.
- **Export CSV**: current grouped+filtered view → downloaded file.
- **Print/PDF**: a `@media print` stylesheet (hide nav/controls, show period +
  generated-at header, table + KPIs) so the browser's Print → Save as PDF gives
  a clean report. No server-side PDF.
- Design pass with `ui-ux-pro-max` before writing markup; must not look like a
  default template; both themes intentional.

### 5. Docs & release (before packaging, per release pipeline)
- `CHANGELOG.md`, `VERSION`, `PCA-UPGRADE-GUIDE.md` (new "Usage Report" row +
  note the logrotate change), and this spec.
- QA on DEV (seed/replay log lines across several days; verify pivot sums, custom
  range, CSV, print, admin gate both sides, retention warning).
- code-reviewer pass.
- **Stop before cutting a PCA release** — wait for explicit user confirmation
  (CLAUDE.md rule #5).

## Left to the builder

- Exact KPI set/order and chart styling within the `ui-ux-pro-max` direction.
- Scan/row cap constants (pick safe defaults, document them).
- CSV column order and filename (`usage-report_<from>_<to>.csv`).
- Whether the trend is tokens or requests by default (tokens; toggle optional).
