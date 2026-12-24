"""Fixed settings for every test, applied before the app is imported.

These win over .env, so tests can never reach a real database, Paddle, Resend
or the proxy.
"""

import os

os.environ.update(
    ENV="development",
    APP_NAME="ytscript",
    BASE_URL="http://test",
    DATABASE_URL=os.environ.get(
        "TEST_DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/unused_test"
    ),
    SESSION_SECRET="test-session-secret-0123456789-0123456789",
    JWT_SECRET="test-jwt-secret-0123456789-0123456789-0123",
    PROXY_URL="",
    TRANSCRIPT_CONCURRENCY="10",
    TRANSCRIPT_MAX_AGE_DAYS="90",
    RATE_LIMIT_ENABLED="true",
    PADDLE_BASE_URL="http://127.0.0.1:9",
    PADDLE_API_KEY="paddle_api_key_default",
    PADDLE_CLIENT_TOKEN="paddle_client_token_default",
    PADDLE_WEBHOOK_SECRET="test-webhook-secret",
    RESEND_API_KEY="",
    **{
        f"PADDLE_PRICE_ID_{plan}_{interval}": f"pri_{plan}_{interval}".lower()
        for plan in ("STARTER", "PRO", "SCALE")
        for interval in ("MONTHLY", "YEARLY")
    },
)
