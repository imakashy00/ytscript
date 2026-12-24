# ytscript: transcript API plan

## Context

ytscript will be a paid API: the customer sends a YouTube URL and a language, and gets the transcript back. A stored transcript is returned from Postgres. Otherwise it is fetched, returned and stored.

The repo is a generic SaaS starter. It already has Google login, Paddle billing (one plan), Postgres rate limiting and an unused credit ledger. It has no API keys, no transcript code and no tests.

Decisions made: open-source library plus your $4/GB proxies, three paid tiers, and at least 75% margin.

## Pricing

### What a fetch costs

Measured on 2026-12-24 with six videos (19 seconds to 4+ hours), from a home connection without a proxy:

| Method | Data per video | Proxy cost per 1,000 |
|---|---|---|
| Library as shipped (downloads the watch page each time) | 418 KB | $1.67 |
| **Our version (one shared key, no watch page)** | **57 KB** | **$0.23** |

The plan budgets **$0.40 per 1,000**, which leaves room for retries, failed lookups and connection overhead.

### Plans

One credit = one successful transcript, cached or not. Failed requests are free.

| Plan | Monthly | Yearly | Credits/month | Requests/min | Margin monthly | Margin yearly |
|---|---|---|---|---|---|---|
| Free | $0 | – | 100 once | 10 | costs up to $0.04 per user | – |
| Starter | $10 | $100 | 3,000 | 60 | 78.0% | 80.1% |
| Pro | $29 | $290 | 10,000 | 120 | 79.5% | 78.3% |
| Scale | $79 | $790 | 30,000 | 300 | 79.2% | 76.7% |

- **Worst case:** margins assume every credit is used and nothing comes from the cache. They include proxy cost and Paddle's standard 5% + 50¢. Cache hits and unused credits push them higher.
- **Changed from my first suggestion:** Pro drops from 15,000 to 10,000 credits and Scale from 50,000 to 30,000. The larger allowances miss 75%.
- **Not included:** hosting, database and email. At $20/month of fixed costs, you need about 16 fully used Pro plans to stay at 75% overall.
- **The saving is essential:** with the unmodified library these plans would make only about 31–40%.
- **Before launch:** repeat the measurement through your proxy on about 200 videos. If the cost is above $0.40 per 1,000, lower the credits before publishing prices.

## Request flow

`POST /v1/transcripts` with `Authorization: Bearer yts_...` and `{"url": "...", "language": "en"}`

1. Look up the API key, user and subscription in one query. Apply the plan's rate limit.
2. Extract the video ID from the URL (watch, youtu.be, shorts, embed, live). Reject anything else.
3. Return `402` if no credits are left.
4. **Stored:** charge one credit and return it.
5. **Not stored:** release the database connection, fetch through the proxy, then save the transcript and charge the credit in **one commit**, and return it.

The response has `video_id`, `language`, `is_generated`, `cached`, `text`, `segments[{start, duration, text}]` and `credits_remaining`. `GET /v1/usage` returns the credit balance.

**Language rule:** exact match first, then the same base language (`en` matches `en-US`), preferring human captions over automatic ones. If there is no match, return a free `404 LANGUAGE_NOT_AVAILABLE` listing the available languages.

### Changes from your idea and the ChatGPT doc

| Suggested | Plan | Why |
|---|---|---|
| RabbitMQ to store results | Save in the same commit as the charge | That write must happen anyway, so a queue adds a service without a real speed gain |
| `202` plus polling | Return the transcript directly | Successful fetches usually took under a second without the proxy |
| Redis | Postgres | Rate limiting already works there |
| Webhooks, batches, audio transcription | Later | Add a queue when one of these is built |

## Implementation

First step after approval: save this plan as `plan.md` in the repo root.

### 1. Data (`app/models/transcript.py`, `app/models/api_key.py`, one Alembic migration)
- `transcripts`: video ID, language, `is_generated`, `segments` (JSONB), `fetch_bytes`, `fetched_at`; unique on video + language + `is_generated`. Refetched after 90 days.
- `videos`: available languages or the last error, plus when it was checked. Repeat requests for videos without captions then cost nothing for 24 hours.
- `api_keys`: name, visible prefix, SHA-256 hash, last used, revoked. The full key is shown once.
- Import the new models and `app.services.usage` in `alembic/env.py`.

### 2. Fetching (`app/services/transcripts.py`)
- Pin an exact version of `youtube-transcript-api`. Subclass its `TranscriptListFetcher` and override `_fetch_captions_json` to reuse the shared key. Refresh the key every 24 hours or when it is rejected. Keep the library's parsing and error types.
- The library is synchronous, so run it in threads with a concurrency cap.
- Use a 5-second read timeout and up to 5 attempts, each on a new proxy IP, with short growing pauses. No attempt starts after 15 seconds. One caption download took 10 seconds and another timed out during testing, so this matters.
- Never retry permanent errors (private video, no captions).
- Simultaneous requests for the same video share one fetch.
- Log the bytes used by every attempt, including failures, so real cost can be checked.

### 3. API (`app/routes/api_v1.py`, `app/services/api_keys.py`)
- `app/core/middlewares/middleware.py`: skip cookie login for `/v1/`. Today a request without cookies is redirected to the home page.
- `main.py` and `rate_limit.py`: use per-key limits on `/v1/` in place of the global 100/min. Also cap failed lookups per hour (20 Free, 200 paid), because they are free to the customer but use proxy data.
- `exception_handlers.py`: always return JSON on `/v1/`, as `{"error": {"code", "message"}}`.

### 4. Credits (`app/services/usage.py`)
- Replace the trial/paid quotas with free, starter, pro and scale.
- Add a `usage_counters` row per user and period, increased atomically only while under the limit. The current code sums every usage row on each request. Keep `usage_records` as the audit log.
- Let `consume()` join the caller's transaction so the charge and transcript commit together.
- Free credits never reset. A canceled or paused customer falls back to whatever Free credits remain.

### 5. Billing (`settings.py`, `services/subscription.py`, `services/account.py`, `routes/subscription.py`)
- Six Paddle price IDs (three tiers, monthly and yearly). Extend `plan_price_ids()` and `plan_from_price_id()`.
- **Upgrades:** charged pro rata, and that month's extra credits are also pro rata. Otherwise someone could upgrade on the last day and get 30,000 credits for a few dollars.
- **Downgrades (same billing interval):** no refund, and the lower limit applies at once. The dialog says so.
- **Yearly to monthly:** cancel, then buy again when the period ends.
- Remove the 15-day trial from the logic, pages, terms and welcome email.

### 6. Pages (`app/templates/`)
- Dashboard: credits used, create and revoke API keys, and a "try it" form.
- New public `/api-docs` page with curl, Python and JavaScript examples.
- Landing and account pages: real copy and the three plans.
- New settings in `.env.example`: `PROXY_URL` (required in production), price IDs and concurrency.

## Verification

- **Unit tests:** URL parsing, language matching, plan limits, pro rata credits, retry rules and error mapping, with YouTube mocked.
- **Database tests on real Postgres:** the last credit can't be spent twice, a failure is never charged, a transcript and its charge save together, and revoked keys stop working. CI needs a Postgres service because these features don't work on SQLite.
- The two groups use separate databases so they can run in parallel, locally and in CI.
- **Migration:** upgrade, downgrade, upgrade, then `make db-check`.
- **End to end:** with `make up`, create a key and request the same video twice. Expect `cached: false`, then `cached: true`, with two credits used.
- **Paddle sandbox:** buy each tier, upgrade, downgrade and cancel, checking credits each time.
- **Proxy benchmark:** about 200 videos, run in parallel within the proxy's limits. Record success rate, speed and cost per 1,000.

## Risks

- **YouTube's terms:** this uses an undocumented endpoint, which YouTube's terms prohibit. It could break, be blocked or draw a complaint, and storing and reselling captions raises copyright questions. Get legal advice before charging customers.
- **The shared-key method is unproven at scale:** 5 of 6 videos worked in that test and one timed out. It was not tested through your proxy.
- **Paddle fee:** confirm your actual rate, and whether it applies to the tax-inclusive total.
- **Competition:** Supadata lists 30,000 credits at $47/month billed annually, below Scale at $79. Matching that price would drop the margin to about 68%.
