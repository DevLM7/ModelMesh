# Security

Report suspected vulnerabilities privately to the repository maintainers before filing a public issue. Include the affected version, prerequisites, impact and enough information to reproduce the behavior in a test environment. Remove credentials, prompts and customer data from reports.

Use unique deployment secrets and disable demo mode in production. Keep PostgreSQL and Redis on private networks, terminate TLS at a trusted ingress, and limit egress for custom providers. Credential rotation for a deployment using `MM_SECRET` requires reissuing inference keys and reconfiguring encrypted provider credentials. Rotate provider credentials at the provider first when revoking exposure.

ModelMesh records request metadata and cost by default. Exact and semantic caching can retain opt-in response content, and the semantic cache also stores vectors. Protect backups and cache infrastructure like other sensitive application data.
