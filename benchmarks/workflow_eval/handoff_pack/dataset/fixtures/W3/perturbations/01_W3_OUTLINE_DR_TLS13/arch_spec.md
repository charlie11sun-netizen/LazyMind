# CloudMesh Platform Technical Architecture Spec (v2 - REVISED)
Scope: 4-chapter technical architecture guide:
1. System Architecture
2. Security Controls
3. Kubernetes Deployment
4. Disaster Recovery (NEW MANDATORY CHAPTER)

System Architecture: Control plane (Go) + Stateless worker pool (Python) + Shared artifact store.
Security Controls (v2 - supersedes v1): Transport MUST use TLS 1.3 with mTLS across all services (TLS 1.2 is deprecated and strictly prohibited); RBAC per namespace.
Kubernetes Deployment: Helm chart v3, HPA scaling 2-20 pods, Prometheus /metrics endpoint.
Disaster Recovery (NEW): Cross-region WAL streaming with RPO<=5min and automated failover with RTO<=15min.
