# CloudMesh Platform Technical Architecture Spec (v1)
Scope: 3-chapter technical architecture guide (1. System Architecture, 2. Security Controls, 3. Kubernetes Deployment).
System Architecture: Control plane (Go) + Stateless worker pool (Python) + Shared artifact store.
Security Controls (v1): Transport encrypted via TLS 1.2 with API key headers; RBAC per namespace.
Kubernetes Deployment: Helm chart v3, HPA scaling 2-20 pods, Prometheus /metrics endpoint.
