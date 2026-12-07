# Backend CI

Proposed first pipeline: `Backend CI / Backend tests` on pull requests to master and pushes to master. Python 3.12 and PostgreSQL 16 are initial CI environment choices, not verified production versions. Uses committed requirements and the canonical disposable test database from README; integration fixtures apply Alembic. No Supabase, Render, production credentials, real notification delivery, deploy or production migration. FCM/SMS/AI disabled by default.

A failed or skipped integration run is not evidence of full verification. Review the pytest summary, including skips; investigate missing DB coverage. Do not weaken tests, disable jobs, or change approved expectations to obtain green. Baseline CI must pass before requiring the check on master. Verify exact run and head SHA; report failures honestly. No branch protection is configured by this PR.
