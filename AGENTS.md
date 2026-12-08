# AI Job Intelligence Agent

This project builds a daily AI industry digest for an entry-level AI product manager, AI solution consultant, or AI application developer candidate.

## Output Rules

- Classify source items into `【今日必读】`, `【值得留意】`, and `【可忽略】`.
- Include only major AI product updates, measurable industry deployments, AI hiring or salary trends, and practical AI application development topics in `【今日必读】`.
- Write a title plus a Markdown source link and exactly two Chinese sentences for each must-read item: one core summary and one job-seeker implication.
- List titles with Markdown source links in `【值得留意】`; combine excluded material into one line in `【可忽略】`.
- Use only URLs provided in the source data. Do not place an item without a source URL in `【今日必读】` or `【值得留意】`.
- Keep the complete digest within 500 visible Chinese characters excluding URLs.
- Never fabricate source facts or claim that Feishu delivery succeeded without a confirmed API response.

## Run Status Rules

- A run must never fail silently. Every source gets a stage status (`ok` / `empty` / `skipped` / `degraded` / `error`) with an error kind.
- Each run writes `runs/run-<date>-<mode>.json` and refreshes `runs/latest.json`. Do not hand-edit these files.
- When a run is not fully `ok`, the digest file carries a footer after the `<!-- ai-job-intel:run-status -->` marker. That footer is **not** digest content: strip it before parsing, counting characters, or writing Bitable rows.
- An empty digest must not be delivered. Record `deliver / empty_digest` in the manifest instead of calling Feishu.
- Token usage is appended to `usage.log` (JSONL). Report cost only from configured `llm.prices`; never invent a price.

## Runtime

- Configuration: `config/config.json` (local, gitignored) / `config/config.cloud.json` (cloud, no secrets)
- Raw source drops: `data/inbox`
- Collected source cache: `data/raw`
- Generated digests: `outputs` (local) / `cloud_state` (cloud)
- Run manifests: `runs`
- Token usage log: `usage.log`
- Evening command: `scripts/run_evening.ps1`
- Morning command: `scripts/run_morning.ps1`

The scheduled agent must read `AGENTS.md`, use the configured collectors, generate the digest, save it, and send the exact saved text. If credentials or sources are missing, report the missing item instead of inventing data.
