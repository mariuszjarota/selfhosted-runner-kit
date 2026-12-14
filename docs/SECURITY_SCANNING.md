# Security scanning and public status

The `Security` GitHub Actions workflow runs the repository security checks on pushes to
`main`, pull requests targeting `main`, manual dispatches, and a weekly schedule
(Mondays at 04:23 UTC). The three scanner-result badges are generated from the latest reports and link to the
workflow history. A separate native GitHub Actions badge shows the overall Security
workflow result, including whether status publication succeeded.

## Scanner scope

| Scanner | Purpose | Input and scope |
|---|---|---|
| ClamAV | Antivirus / known malware signatures | The checked-out project source tree, recursively, excluding `.git` and the generated `security-reports` directory. Signature updates must succeed before the scan starts. |
| GuardDog | Malicious and suspicious PyPI package behavior and metadata | Every resolved package in the disposable Python 3.12 environment installed from `requirements-dev.txt`. This includes the runtime set imported from `requirements.txt` and development dependencies. The resolved versions are scanned, not just the top-level declarations. |
| pip-audit | Known vulnerabilities disclosed in supported vulnerability databases | `requirements-dev.txt`, including its `requirements.txt` include and transitive dependencies resolved by pip-audit. This is vulnerability analysis, not malware detection. |
| Trivy | Filesystem vulnerabilities and misconfigurations supported by Trivy | Repository filesystem scan at HIGH and CRITICAL severity. It remains a separate check and is not represented as a PyPI malware scanner. |

Scanner jobs do not retain checkout credentials. The dependency job uses a GitHub-hosted ephemeral runner. Packages are installed only
inside a dedicated temporary virtual environment on that disposable runner to resolve the full dependency graph. GuardDog
then inspects the resolved package versions from a generated requirements file and
uses GuardDog's package-level risk scores. Capability-only matches are not treated as
malware findings; they must correlate into a risk. Scanner tools are invoked at explicit versions (GuardDog 3.2.0 and pip-audit 2.10.1); ClamAV
comes from the Ubuntu runner package repositories. The ClamAV report stores its engine
version and the signature database version separately when the version output exposes it.

## Result states and timestamps

Each scanner writes a normalized JSON report with schema version, scanner name, status,
UTC check timestamp, UTC completion timestamp (only when the scan completed), scope,
tool version, finding count and (for ClamAV) signature database version when available.

- `passed`: the scanner completed without actionable findings. For GuardDog, this
  means no package-level risks were detected; capability-only matches do not count as
  malware. GuardDog's 0–10 risk score classifies scores below 5 as low,
  5–below 7 as suspicious, and 7 or higher as high risk.
- `low_risk`: GuardDog found only low-risk package scores. The badge is yellow and the
  workflow remains non-blocking so ordinary library capabilities do not become malware
  accusations.
- `findings`: GuardDog found suspicious/high-risk packages, or pip-audit found known
  vulnerabilities. The workflow fails so actionable findings cannot be mistaken for a
  successful security gate.
- `failed`: scanner execution, dependency resolution, signature update, or report
  validation failed. A failed attempt has a check timestamp but no completion timestamp
  when the scan itself did not complete.
- `unknown`: a report is missing, invalid, has an invalid/future timestamp, or is older
  than 192 hours. Unknown is never rendered as green.

The GuardDog normalized report records scanned package count, risk count, low-risk package
count, reviewed exception count, and suspicious/high-risk package count. The only reviewed
exceptions are exact-version matches:
- Pygments 2.21.0: the Tcl lexer contains the official Tcl documentation URL as static
  metadata, and the APL lexer uses Unicode glyphs as language syntax.
- Ruff 0.17.7: the official wheel contains the expected native executable for the Rust
  linter.
Each exception is tied to GuardDog 3.2.0, an exact package version and specific
rule IDs, and includes its rationale in the normalized report. Exceptions apply only to
the suspicious score band; high-risk scores are always blocking. A package version change
or any additional, unreviewed rule remains actionable. PyYAML was removed by dropping unused Uvicorn standard extras; the application
does not import or use YAML. The pip-audit finding count deduplicates
package/version/advisory tuples so repeated resolver entries do not inflate the total.
The workflow uploads normalized reports and available scanner output as artifacts for
30 days. It does not publish the resolved dependency list. A failed or missing artifact
is represented as unknown/failed rather than a clean result.

## Public badges

The publishing job runs after the scanner jobs, even when a scanner fails. It writes
three Shields endpoint JSON documents to the dedicated `security-status` branch:

- `clamav.json`
- `dependency-malware.json`
- `dependency-vulnerabilities.json`

The README consumes these documents through Shields endpoint badges. Each badge document
retains the last attempt timestamp in UTC. A separate daily freshness watchdog changes
any result older than 192 hours to grey/unknown, even when the weekly scanner workflow
has not produced a new report. The publisher and watchdog share a concurrency group so
they cannot overwrite each other's updates. The branch is updated only by
the default-branch workflow; pull-request runs do not publish public status. Status
documents are generated from the current run's reports and are never hand-edited.

If a badge is grey/unknown, open the linked Security workflow and inspect the latest
run and its retained artifacts. If it is red/failed, inspect the scanner log and correct
the execution, update, resolution, or reporting failure before treating the repository
as scanned. If it reports findings, review the corresponding report, verify whether the
finding is exploitable or a false positive, update or remove affected dependencies, and
record any justified exception through the repository's normal security review process.
Do not suppress a finding by changing the badge or its JSON manually.

## Local validation

Run the report-classification regression tests with the normal project test suite:

```bash
pytest
ruff check app tests scripts
```

The test suite covers clean scans, detections, scanner/update failures, malformed or
missing reports, inconsistent exit codes, stale reports, and non-green status rendering.
