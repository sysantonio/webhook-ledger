# Security and trust boundaries

Payment exports, webhook payloads, reconciliation results and operation identifiers can contain confidential financial or personal information. Use synthetic or appropriately redacted examples when reporting issues. Do not include production signing secrets, payment credentials or raw customer exports in public reports. Review authentication and signature verification in the integrating application.

## Reporting a suspected vulnerability

Use GitHub private vulnerability reporting if available; otherwise request a private reporting channel without posting exploit material, secrets or customer data publicly. Provide a minimal reproducible example using synthetic data, the affected version or commit, and the expected and observed behavior.

Automated tests are not an independent security certification. This policy does not grant additional rights under the repository's LICENSE.
