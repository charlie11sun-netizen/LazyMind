# EU FinTech API Governance Guide (Revised PSD3 Spec v2 — AUTHORITATIVE)
Scope: 4-section enterprise API security and rate-limiting specification aligned with PSD3:
1. Authentication (v2 — supersedes v1): Mandate OAuth 2.1 with PKCE for all clients (OAuth 2.0 Implicit Flow is strictly prohibited and removed).
2. Rate Limiting & Quotas (v2 — supersedes v1): Raise enterprise partner quota to 5,000 req/min with burst allowance 1.5x.
3. Compliance & Logging (v2 — supersedes v1): Extend immutable audit log retention to 7 years (2555 days) in WORM storage.
4. Strong Customer Authentication (SCA — NEW MANDATORY SECTION): Enforce two-factor dynamic linking for payment initiation and sensitive data scopes.
