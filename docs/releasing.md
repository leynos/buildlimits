# Release Buildlimits

## Before authorizing a tag

The maintainer must verify ownership of `buildlimits` on PyPI or register a
pending publisher for the first upload. Bind the publisher to
`leynos/buildlimits`, workflow `release.yml`, environment `pypi`. Create that
GitHub environment with required reviewers and restrict deployment to protected
release tags. Check repository permissions, then set the GitHub repository
variable `PYPI_PUBLISHER_CONFIGURED` to `true`. Remove that confirmation when
the binding changes. The workflow cannot prove account ownership.

Qualify installation and the service configuration separately. On Python 3.14,
run `uv build --no-create-gitignore` with an empty `dist` directory, then run
`uv run --locked --only-group release python -m scripts.release_qualification`.
The build action installs each archive in a fresh environment and runs
`build-limits-setup --render` outside the checkout. This leaves services
inactive. The inventory requires a pure Python WHEEL header matching the
filename and a complete RECORD with SHA-256 digests and sizes for every other
wheel file. Exercise the isolated publication checks with
`uv run --locked python -m pytest tests/test_release_recovery.py`.

After release approval, the protected tag must equal `v` followed by the
project version, for example `v0.3.0rc1` for a release candidate. Confirm the
tag commit, artefacts and environment before approving the Trusted Publishing
job. Verify both published digests, provenance and an index installation after
publication.

The workflow checks the version and build, validates the archives, and creates
or reuses the GitHub draft before the PyPI publisher runs. PyPI receives only
files absent from its index. The final job checks the published PyPI files, the
draft's matching assets, and their retained provenance before making the GitHub
release public. The rationale and immutable-asset policy are recorded in
[ADR 027](adrs/adr-0027-verified-release-publication.md).

## Recover an interrupted attempt

Rerun the same tag without moving it. Each tag has one active run and one
pending retry. A newer retry can replace a pending retry. It cannot interrupt
an active upload. Wait for the active run to finish before submitting another
retry if each attempt needs its own result. The pinned workflow validators
reject the extended queue option, so this follows the same concurrency policy
as Cuprum.

The CLI reports one bounded outcome per invoked phase, for example
`release phase=recover-release outcome=failed`. It also records elapsed time
and the GitHub run identifier. Phase names are fixed; the workflow emits no
metrics, so job logs and annotations are the diagnostic surface. A timed-out
client names the allowlisted program and deadline. A non-zero client exit
reports its command label and exit code, but does not print captured standard
error because it may contain sensitive details. A public release requires
manual inspection. The workflow refuses to modify it, even on a retry. Only the
expected distribution pair and run-specific Sigstore bundles are allowed on a
draft. The workflow checks this inventory before uploads and again before
publication.

Each attempt signs only the wheel and source archive. The draft job verifies
the exact file subject, workflow, tag and commit with GitHub CLI 2.102.0 or
later. It retains each required bundle under its run and attempt number before
adding distribution bytes. PyPI bytes take precedence, followed by verified
GitHub bytes, then this build. A retry may use two different bundles for the
pair. A bundle that fails verification or covers another file does not prevent
checking the remaining candidates. Every distribution still requires a
successfully verified bundle with its exact filename and digest. Exhausting the
candidates reports the verifier failure count and stops publication. Preserve
the draft and all earlier bundles. A missing proof, unexpected digest or
conflict requires investigation. Never use `--clobber` or replace an asset to
force agreement.

The protected job stages only missing files and uses OpenID Connect (OIDC) with
PyPI attestations. The final job polls the Simple index for up to twelve reads,
reports retry counts, and checks both digests and the retained proofs before
publishing the draft. Inspect the job logs and failure annotation before
retrying an outage. Resolve any digest or provenance conflict before retrying.

## Implementation sources

The release-only dependency group provides Cyclopts and Cuprum for bounded,
allowlisted client calls. The runtime package remains independent. The workflow
and helpers adapt these revisions, as recorded in
[ADR 027](adrs/adr-0027-verified-release-publication.md).

- [Falcon-correlate revision
  `39c63357c4500ca29a4f458f6bf8156d7b3aee25`](https://github.com/leynos/falcon-correlate/commit/39c63357c4500ca29a4f458f6bf8156d7b3aee25)
  supplies pure build and version checks, index decoding, staging, and bounded
  retry logic.
- [Cuprum revision
  `f43017ccb4fb4b1ad3f6024c807efab40d0687b6`](https://github.com/leynos/cuprum/commit/f43017ccb4fb4b1ad3f6024c807efab40d0687b6)
  supplies the GitHub CLI version floor, exact subject checks, and source
  identity constraints.
- [FemtoLogging revision
  `8d5974f65713ab9f17bbaaf1efd17c15da953955`](https://github.com/leynos/femtologging/commit/8d5974f65713ab9f17bbaaf1efd17c15da953955)
  informs per-file evidence matching and delayed publication. Buildlimits
  verifies the draft pair before handing it to the publisher, so an interrupted
  upload leaves recoverable evidence.

The draft job runs `ensure-draft` before `recover-release`. The former only
looks up or creates the draft. The latter returns the selected proof inventory
and its command adapter writes the configured proof file for final readback.
`ATTESTATIONS_DIR` selects the local evidence directory explicitly. Recovery
receives a release adapter and the exact signer, predicate and source identity
from the workflow composition root. The adapter owns client commands, file
hashing, local replacement and candidate bundle discovery.

The Simple index deliberately accepts HTTP 404 while a pending publisher has no
project page. Its curl arguments preserve that response for the retry policy.
Distribution downloads require HTTP success and keep their HTTPS-only policy.
