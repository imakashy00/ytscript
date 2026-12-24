# YouTube Transcript SaaS — System Design & Pricing

**Status:** Recommended MVP design  
**Last reviewed:** 2026-12-24  
**Goal:** Fetch transcripts quickly and reliably, expose them through a web app and/or API, and keep unit economics predictable as usage grows.

> **Important product constraint:** Decide how transcript text may be obtained before building the ingestion layer. The official YouTube Data API can list public-video caption-track metadata, but `captions.download` requires permission to edit the video's captions. YouTube's developer policies prohibit scraping YouTube applications and using undocumented APIs. Do not make scraping or a private/undocumented endpoint the only source for a paid product. Use authorized caption access, a provider whose licensing and terms cover your intended use, or audio/media supplied by a user who has the rights to process it. See [official caption listing docs](https://developers.google.com/youtube/data/reference/rest/v3/captions/list), [caption download docs](https://developers.google.com/youtube/data/reference/rest/v3/captions/download), and [YouTube API developer policies](https://developers.google.com/youtube/terms/developer-policies/). Get legal advice on the exact product and provider contract before launch.

## 1. Executive recommendation

Build a **small asynchronous system**, not a microservice maze:

- **API:** FastAPI, with validation and authentication kept fast.
- **Durable job state:** PostgreSQL. Use a `jobs` table and workers that claim rows with `FOR UPDATE SKIP LOCKED`; this keeps accepted jobs durable even if Redis restarts.
- **Cache, rate limits, short-lived locks:** Redis. Cache only where the source/provider terms and applicable rights allow it.
- **Workers:** Separate process/service from the API. Start with one worker service and bounded concurrency; scale worker replicas independently.
- **Storage:** PostgreSQL for job state, billing ledger, and ordinary-sized transcript records. Use object storage only for larger user uploads/exports and only when permitted. Do not download or retain YouTube video/audio as a shortcut around source restrictions.
- **Billing:** Monthly subscription with included transcript credits, optional top-ups, and a separate duration-based meter for audio transcription.

The key performance rule is: **never make a browser/API request wait for a long external fetch or transcription job**. Return a cached result quickly, or return `202 Accepted` with a job ID and let the client poll or receive a webhook.

## 2. Architecture

```mermaid
flowchart LR
    U[Web app / API client] --> E[CDN / WAF / rate limiting]
    E --> A[FastAPI API]
    A --> P[(PostgreSQL)]
    A --> R[(Redis: cache, limits, locks)]
    P --> W[Transcript workers]
    W --> S[Source adapter]
    S --> Y[Authorized YouTube captions]
    S --> L[Licensed transcript provider]
    S --> M[User-supplied authorized media / ASR]
    W --> P
    W --> R
    W --> H[Webhook delivery worker]
    H --> U
```

### Components and responsibilities

| Component | Responsibility | Keep it simple |
|---|---|---|
| FastAPI API | Auth, URL validation, quota reservation, idempotency, job creation/status, serving finished result | Do not perform slow fetches or ASR inline |
| PostgreSQL | Users, API keys, subscriptions, jobs, transcripts/metadata, usage ledger, webhook delivery records | It is the source of truth for job and billing state |
| Redis | Rate limiting, short-lived dedupe locks, optional permitted cache | Treat it as disposable; accepted work must still be recoverable from PostgreSQL |
| Worker | Claim jobs, call source adapters, normalize transcript, persist results, finalize billing | Set bounded concurrency and per-provider limits |
| Source adapter | A stable internal interface for each authorized/licensed source | Keep provider-specific errors and response formats out of the API layer |
| Webhook worker | Deliver `job.completed` / `job.failed` notifications with retries | Never let a slow customer webhook block transcript processing |
| Object storage | User-provided uploads or large exports | Use short-lived signed URLs, size caps, and lifecycle deletion rules |

## 3. Transcript access strategy (make this decision first)

Create a common `TranscriptSource` interface with methods such as `can_handle(request)`, `fetch_transcript(request)`, and `classify_error(error)`. Implement only sources that you are authorized and contractually allowed to use.

1. **Authorized creator-owned captions:** OAuth flow for a channel/video that the authorizing account is allowed to manage, using the official API where applicable.
2. **Licensed transcript provider:** Use a provider whose written terms explicitly cover commercial retrieval, storage/caching, redistribution to your customers, retention, and AI processing if you offer summaries. Check its limits and unit cost before choosing it.
3. **User-supplied media:** Let users upload an audio file they are entitled to process, then send it to a speech-to-text provider. This can be a fallback when there are no captions, but do not silently download YouTube media unless your rights and the provider/source terms allow it.

Return explicit, stable failure codes such as `CAPTIONS_UNAVAILABLE`, `ACCESS_NOT_AUTHORIZED`, `VIDEO_UNAVAILABLE`, `SOURCE_RATE_LIMITED`, `SOURCE_TEMPORARY_FAILURE`, and `TRANSCRIPTION_TOO_LONG`. Avoid promising that every public video will work. A failure caused by unavailable captions or denied access should not be retried endlessly.

## 4. Request and processing flow

### `POST /v1/transcripts`

Request example:

```json
{
  "url": "https://www.youtube.com/watch?v=VIDEO_ID",
  "language": "en",
  "format": "json",
  "timestamps": true,
  "webhook_url": "https://customer.example/webhooks/transcripts"
}
```

Require an API key and recommend an `Idempotency-Key` header. Validate URL host and video ID, reject malformed URLs, apply plan limits, and verify webhook URLs against SSRF (prefer pre-registered HTTPS URLs; block private, loopback, link-local, and internal IP ranges after DNS resolution).

**Processing sequence:**

1. Authenticate the user and enforce request-size, plan, rate, and concurrency limits.
2. Canonicalize the video URL to a source ID; normalize language and options.
3. Check the idempotency key. Repeated requests with the same key return the original job/result rather than charge twice.
4. Check for a result that may be reused under the source/provider license and cache policy. A cache hit can return `200 OK` immediately.
5. In one PostgreSQL transaction, create/reuse a job and reserve the estimated quota/credits. Unique constraints prevent duplicate jobs and double reservations.
6. Return `202 Accepted` with `job_id`, `status_url`, and a polling hint. Do not hold the HTTP connection open while a worker fetches a transcript.
7. A worker claims the job, calls the selected source adapter with a strict timeout, normalizes the response, and validates the transcript.
8. On success, persist the permitted result, finalize the usage ledger, mark the job `succeeded`, and queue a webhook. On a permanent failure, release the reservation and mark the job `failed`. On a retryable failure, schedule a retry.
9. `GET /v1/transcripts/{job_id}` returns status; when complete, it returns the normalized result or a result URL.

### Response examples

Accepted:

```json
{
  "job_id": "trn_abc123",
  "status": "queued",
  "status_url": "/v1/transcripts/trn_abc123",
  "poll_after_ms": 800
}
```

Completed:

```json
{
  "job_id": "trn_abc123",
  "status": "succeeded",
  "video_id": "VIDEO_ID",
  "language": "en",
  "segments": [
    { "start": 0.0, "duration": 2.4, "text": "Example transcript segment." }
  ]
}
```

Keep the response contract stable regardless of whether a result came from creator-owned captions, a licensed provider, or authorized user media. Never expose provider secrets or raw upstream error messages.

## 5. Data model

Use UUIDs or opaque, non-sequential public IDs. Add `created_at` and `updated_at` to mutable records. Suggested first version:

### `transcript_jobs`

- `id`, `user_id`, `project_id`
- `idempotency_key_hash` (unique per user/project where provided)
- `source_type`, `source_video_id` or safe source identifier
- `language`, `format`, `timestamps_requested`
- `status`: `queued | running | retry_wait | succeeded | failed | canceled`
- `attempt_count`, `next_attempt_at`, `lease_expires_at`, `worker_id`
- `transcript_id` nullable, `failure_code` nullable, safe `failure_detail` nullable
- `credits_reserved`, `credits_charged`, `started_at`, `finished_at`, timestamps

### `transcripts` (only store if source terms/rights allow)

- `id`, `source_id`, `language`, `source_type`, `content_hash`
- normalized `segments` (JSONB) or a text/object-storage reference for large content
- `duration_seconds`, `word_count`, `created_at`, `expires_at`, `retention_policy`
- tenant/owner reference as required by the source contract

Do not assume a globally shared cache is allowed. A global cache across tenants can create rights, privacy, and contract problems. If reuse is permitted, scope it according to provider terms and the customer's authorization.

### `usage_ledger` (append-only)

- `id`, `user_id`, `subscription_id`, `job_id`
- `event_type`: `reserve | charge | release | refund | top_up | plan_grant`
- `transcript_credits_delta`, `audio_minutes_delta`
- `idempotency_reference`, `created_at`, optional audit metadata

Update the job and ledger in database transactions. The ledger—not a mutable `credits_remaining` field alone—is the audit trail. A materialized balance can be maintained for speed, but it must reconcile to ledger events.

### `subscriptions` and `api_keys`

- Subscription: provider customer ID, plan, status, current period start/end, cancellation state, and purchased entitlements.
- API key: visible prefix, secure hash, scopes, last-used timestamp, created/revoked timestamps. Show the raw key only once. Never log it.

### Useful indexes / constraints

- `transcript_jobs(status, next_attempt_at, created_at)` for worker claims.
- `transcript_jobs(user_id, created_at DESC)` for dashboards.
- Unique idempotency constraint scoped to the user/project.
- Unique logical source/result key only when reuse is allowed by the provider contract.
- `usage_ledger(user_id, created_at DESC)` and `usage_ledger(job_id)`.

## 6. Queueing, retries, and reliability

For an early-stage product, PostgreSQL-backed jobs are a good default because they are durable and avoid operating a separate queue system immediately. Workers can claim work using a transaction with `FOR UPDATE SKIP LOCKED`. Poll at a modest interval with jitter. When throughput grows or database polling becomes measurable, move enqueue/delivery to a managed durable queue (for example, SQS or a cloud task queue) while keeping PostgreSQL as the business-state source of truth.

Worker rules:

- Use a lease (`lease_expires_at`) so a job can be reclaimed if a worker dies.
- Limit provider request duration; use connect/read timeouts and a total deadline.
- Retry only transient failures: timeouts, connection failures, selected `429`s, and `5xx`s. Respect `Retry-After` where available.
- Use exponential backoff with jitter, for example 1s, 3s, 10s, then longer bounded delays. Cap attempts (e.g. 4 or 5), then send to a failed/dead-letter state for inspection.
- Do not retry bad URLs, unavailable captions, authorization failures, or other permanent `4xx` failures.
- Enforce per-provider concurrency and rate limits; a provider-wide outage should not consume all worker slots.
- Make the completion operation idempotent. A worker retry must not charge credits twice or emit duplicate successful webhooks without a stable event ID.
- Separate transcript work from webhook delivery; retry webhook delivery independently and expose delivery attempts in the dashboard.

**At-least-once execution is fine; exactly-once side effects are not a realistic queue promise.** Use idempotent job completion and ledger keys so retries do not create duplicate charges.

## 7. Performance design

### Fast path

- Validate the URL locally and avoid unnecessary metadata calls.
- Return a permitted cached result directly when available.
- Keep API handlers async and small. Never run blocking SDK calls or ASR inside the event loop.
- Reuse HTTP clients, database pools, and connections instead of constructing them per request.
- Keep transcript formats normalized and avoid repeated JSON transformations.

### Slow path

- A worker should call only the selected source adapter—not try every provider sequentially on every request.
- Use bounded parallelism. More workers are not automatically faster if the upstream provider rate-limits you.
- If a source supports bulk jobs or callbacks, use those for batch requests rather than launching thousands of independent calls.
- Use pagination or batch caps for large playlists. Report per-item success/failure instead of failing the whole batch for one video.

### Initial service-level objectives (targets, not guarantees)

- Cached/API status requests: p95 under 200 ms, excluding client network latency.
- Accept a valid job and persist it: p95 under 300 ms.
- Job acceptance durability: every `202` maps to a durable PostgreSQL job row.
- Successful transcript latency: measure p50/p95 separately by provider and video length; do not promise a universal fixed time before you have production data.
- Track provider-success rate separately from platform availability. A deleted/private video or missing captions is not the same as your API being down.

## 8. Caching and retention

Caching reduces latency and upstream cost, but **only use it if the relevant provider contract, creator authorization, and applicable policies permit it**. Do not treat public accessibility as permission to permanently store or redistribute transcript content.

Where reuse is permitted:

- Key by source ID + language + transcript method/version + relevant options.
- Use explicit expiry and invalidate on known source changes/deletions where required.
- Store `content_hash` and adapter/version to detect changes.
- Do not put transcript text or API keys in logs.
- Provide deletion and retention controls for user uploads and generated transcripts.
- Keep provider/creator-specific data separated where their terms require it.

## 9. Security and abuse prevention

- HTTPS everywhere; secrets in environment/secret manager, not in the repository.
- Store API-key hashes rather than raw keys and support instant key rotation/revocation.
- Rate-limit by key, user, IP, and provider. Add per-plan concurrency and batch-size limits.
- Treat all URL fields as untrusted. Protect against SSRF, redirects to private networks, DNS rebinding, and oversized responses.
- Verify webhook destinations, sign webhook requests (HMAC), include a timestamp and event ID, and document retry semantics.
- Encrypt OAuth refresh tokens at rest and request only the scopes currently required. Revoke/delete authorized data when required by the applicable policy.
- Enforce `user_id` ownership checks on every query; do not trust IDs supplied in the URL as authorization.
- Cap upload size, content type, duration, and processing budget. Scan uploads if the threat model requires it.
- Keep logs minimal: `job_id`, adapter, status, duration, error code, and trace ID—not transcript bodies, secrets, or uploaded media.

## 10. Pricing: monthly vs per-video vs transfer amount

### Recommendation

Use **monthly plans with a monthly transcript-credit allowance**, plus **one-time top-ups** for uneven use. Do not bill on bytes transferred for transcript retrieval: transcript text is relatively small and bandwidth is a poor proxy for the value or processing cost. Do not expose LLM tokens as your main pricing unit; most customers cannot predict them.

Use two internal usage meters if your product supports both caption retrieval and speech-to-text:

1. **Transcript credits:** one credit per successful, billable transcript result for a video/language. A failed lookup is free. A duplicate request with the same idempotency key is never charged twice. Decide whether permitted cache hits within the same customer's retention window are free; write that rule clearly.
2. **Audio transcription minutes:** meter the actual duration processed when ASR is used. Round up to a clear unit (e.g. the next whole minute) and show the estimate before processing where possible. This cost scales with audio duration and should not be priced like a simple caption lookup. If you prefer one visible credit system, debit a documented number of credits per audio minute, based on real provider costs.

If you later add summaries, embeddings, or chat over transcripts, include a reasonable allowance and meter unusually expensive generation separately. Keep raw transcript credits distinct from AI-generation usage in your internal ledger.

### Suggested launch pricing to test (API-first product)

These are **starting hypotheses**, not final prices. They assume the transcript source is licensed/authorized and that your measured provider cost leaves healthy margins.

| Plan | Price | Included usage | Suggested limits |
|---|---:|---:|---|
| Free | $0 | 25 transcript credits, one-time | 1 concurrent job; small daily request limit |
| Starter | $5/month | 500 transcript credits/month | 2 concurrent jobs; basic API access |
| Pro | $15/month | 2,500 transcript credits/month | 5 concurrent jobs; batch requests and webhooks |
| Growth | $39/month | 10,000 transcript credits/month | 10 concurrent jobs; higher rate limits and usage analytics |
| Top-up | $10 one-time | 2,500 transcript credits | Purchased credits stack on the subscription; make expiry policy explicit (recommend no expiry if unit economics permit) |

Also offer annual billing at roughly 15–20% off after retention is proven. Monthly plan credits can reset each cycle; top-up credits can be non-expiring. Keep a clear rule for which credits are spent first (typically monthly credits, then top-ups). These prices are deliberately a test grid—some existing providers compete at very low per-credit prices, so do not copy them without comparing upstream cost, reliability, feature set, and support burden.

For a **consumer app that creates notes**, sell the outcome instead of exposing API details: e.g. free trial with a small number of videos, a low-cost monthly plan with a set number of videos, and a higher plan with more videos plus summaries/exports. Internally, still meter transcript credits and AI usage separately. Avoid claiming “unlimited” unless you define fair-use limits and can afford worst-case usage.

### Pricing mechanics

- Reserve estimated usage atomically when a job is accepted; finalize the charge only after success.
- Release the reservation for permanent failures and exhausted retries. Never charge for an invalid URL, unavailable captions, or provider error unless your pricing page explicitly explains a non-standard case.
- Calculate audio-minute charges from actual processed duration, with a maximum duration/credit limit per job.
- Show users remaining monthly credits, top-up balance, recent charges, and expected cost before expensive ASR work.
- Have idempotent webhook handling for payment-provider events. Do not let a duplicate payment webhook grant credits twice.
- Keep an append-only usage ledger and reconcile it with subscription/payment state.

### Set final prices using unit economics

Before locking pricing, benchmark a representative set of videos and calculate the **marginal cost per successful transcript**:

`variable cost = provider fee + ASR cost (if any) + storage/egress + payment fees + variable infrastructure`

Then set a target gross margin (for example, 75–85%) and back into the minimum sustainable price. Also account for failed attempts, retries, free-tier abuse, support, and payment fees. If the provider costs more than the price grid allows, change the provider or raise prices rather than hoping scale will fix it.

Useful market references checked on 2026-12-24: [TranscriptAPI pricing](https://transcriptapi.io/pricing) lists $49/month for 25,000 credits and $10 for a 2,500-credit top-up; [YouTubeTranscriptAPI pricing](https://youtubetranscriptapi.com/pricing) lists a $3/month 1,000-credit introductory/founding price and $7/month for new subscriptions after that offer, with prices marked as of November 2026. These are competitive reference points, not proof that their source methods or contract terms are suitable for your product.

## 11. Observability and operations

Track at least:

- API request rate, p50/p95/p99 latency, error rate, and authentication/rate-limit failures.
- Queue depth and oldest queued-job age; time from accepted → started → completed.
- Success/failure rate per source adapter and error code; provider `429`, `5xx`, timeout, and circuit-breaker state.
- Worker utilization, retries per job, expired leases, dead-letter count, and webhook delivery failures.
- Credits reserved/charged/released, ASR minutes, cost per successful result, gross margin by plan, and free-to-paid conversion.

Use structured logs and trace IDs across API → job → worker → provider. Alert on queue-age growth, a sudden source-success decline, payment webhook failures, and repeated database/Redis failures. Keep backups for PostgreSQL and test restoring them; a backup that has never been restored is unproven.

## 12. Deployment and scaling plan

### Phase 1 — MVP

- One FastAPI service, one PostgreSQL database, one Redis instance, one worker service, and a payment provider.
- Start with 1–2 worker processes and strict provider concurrency limits; tune after load tests rather than using unlimited concurrency.
- Deploy API and worker as separate services so a transcript spike does not starve normal API requests.
- Add a scheduled worker check for expired leases and retryable jobs.

### Phase 2 — early growth

- Scale API replicas separately from workers.
- Add managed PostgreSQL backups, connection-pool limits, dashboards/alerts, and webhook retry queue.
- Move large uploads/exports to object storage with lifecycle policies.
- Add batch endpoints and per-workspace usage reports.

### Phase 3 — clear bottlenecks only

- Move from PostgreSQL polling to a managed durable queue when polling/locking is measurably consuming database resources or queue latency requires it.
- Add provider-specific worker pools when one source has different latency, limits, or costs.
- Add read replicas or partitioning only after query/size evidence supports it. Do not start with Kafka, Kubernetes, microservices, or sharding just to look scalable.

## 13. Implementation checklist

1. Confirm a compliant/authorized transcript source and review its terms for commercial usage, retention, caching, redistribution, and AI processing.
2. Implement one source adapter and a normalized transcript schema.
3. Build `POST /v1/transcripts`, `GET /v1/transcripts/{id}`, and a small dashboard.
4. Add durable jobs, lease recovery, retries, permanent/transient error classification, and idempotency.
5. Add transactional credit reservation/finalization/release and the append-only usage ledger before charging customers.
6. Add source-specific timeouts/concurrency limits, rate limiting, and cost monitoring.
7. Add signed webhooks and batch processing only after the single-video path is stable.
8. Test duplicate submissions, worker crashes, provider 429/5xx, unavailable captions, expired OAuth authorization, webhook failures, payment webhook duplication, and database restart/recovery.
9. Run load tests with realistic source latency and rate limits; then tune worker count and plan concurrency.
10. Launch with a small free allowance and measure success rate, cost per successful result, repeat usage, and free-to-paid conversion before changing prices.

## 14. Final decisions

- **Architecture:** FastAPI + PostgreSQL durable jobs + separate bounded workers + Redis for cache/rate limits.
- **Fastest response:** synchronous only for authorized, permitted cache hits; otherwise `202 Accepted` and background processing.
- **Reliability:** lease-based recovery, bounded retries with jitter, idempotent completion/billing, per-provider concurrency limits, and visible failure codes.
- **Pricing:** monthly included credits plus one-time top-ups; bill successful transcript results, not bytes transferred. Meter audio transcription by actual audio minutes.
- **Biggest launch risk:** source access and rights, not server performance. Validate that first, then optimize based on measured latency and cost.
