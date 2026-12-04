# Security review before pushing

Run the security gate on the exact outgoing commit and destination. Review the
complete patch and commit metadata for credentials, personal data, private
configuration, test inbox data and unpublished operational evidence.

Install Git, Python 3.12, Gitleaks and Node.js, then run
`sh scripts/install-pre-push.sh` in each checkout. Use one branch per push.
Add these review trailers to the reviewed outgoing tip:

- `Security-Standards`
- `Security-Checks`
- `Security-Fixes`
- `Security-Remaining`
- `Security-Gate: pass`

The hook checks exact refs, public paths, outgoing secrets, runtime dependency
declarations, and the Apps Script simulation. GitHub Actions reruns the gate
and the default branch requires a pull request and the Security gate check.

Review current applicable NIST, IETF, CISA, OWASP and provider guidance.
Document key and credential lifecycle, effective protocols, dependency
advisories, cryptographic agility, and post-quantum readiness. Google Apps
Script manages transport and TLS negotiation. Keep Slack credentials in Script
Properties, restrict them to the required route and rotate them outside the
repository. Stop for unresolved high or critical findings.

The [SIOS security policy](https://github.com/uesugitorachiyo/SIOS/blob/main/SECURITY.md)
describes the underlying gate.

The adapted gate is distributed with its [MIT copyright and permission notice](docs/SIOS-SECURITY-GATE-LICENSE.md).
