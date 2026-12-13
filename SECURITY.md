# Security Policy

## Supported versions

Security fixes are applied to the latest default branch and the latest published release.

## Reporting a vulnerability

Do not report exploitable vulnerabilities in public issues. Use GitHub's private vulnerability reporting feature for this repository. Include affected versions, impact, reproduction steps and any suggested mitigation. Do not include live credentials or personal data.

## Security assumptions

The panel has access to the Docker daemon socket and must be treated as root-equivalent. Runner workloads execute workflow code. Keep the panel private, use HTTPS for remote access, scope GitHub tokens narrowly, and isolate the host from sensitive infrastructure.
