# Security Policy

## Supported versions

Security fixes are considered for the latest 0.2.x code on a best-effort basis.
Earlier versions are not supported. GitDb is currently alpha software; no
response or remediation SLA is guaranteed.

## Reporting a vulnerability

Please do not disclose vulnerabilities in public issues. Report them privately
through [GitHub's vulnerability reporting page](https://github.com/charles2ke/GitDB/security/advisories/new).
Include the affected version, reproduction steps, impact, and any proposed fix.
If private reporting is unavailable, contact the repository maintainers
privately before sharing details. Maintainers can coordinate disclosure and
provide updates in the private report.

## Deployment boundaries

GitDb uses GitHub credentials supplied by the caller. Use a short-lived,
least-privilege token and store it in an environment variable or secret manager,
not in source control. Repository access is governed by GitHub permissions;
the library does not add per-document authorization.

The FastAPI server and webapp under `examples/` are demonstrations, not
hardened multi-user services. Run them locally, do not expose them to untrusted
networks, and do not use production credentials with them.
