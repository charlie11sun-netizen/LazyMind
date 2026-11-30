# EU FinTech API Governance Guide (Draft Spec v1)
Scope: 3-section enterprise API security and rate-limiting baseline for European payment partners.
1. Authentication (v1): OAuth 2.0 Implicit Flow with bearer tokens; client secrets rotated quarterly.
2. Rate Limiting & Quotas (v1): Standard partner tier capped at 1,000 req/min with burst allowance 1.2x.
3. Compliance & Logging (v1): Access logs retained for 90 days in regional encrypted object storage.
