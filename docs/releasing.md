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
`python -m scripts.release_inventory`. The build action installs each archive
in a fresh environment and runs `build-limits-setup --render` outside the
checkout. This leaves services inactive. The inventory requires a pure Python
WHEEL header matching the filename and a complete RECORD with SHA-256 digests
and sizes for every other wheel file. Exercise the isolated publication checks
with `uv run --locked python -m pytest tests/test_release_recovery.py`.

After release approval, the protected tag must equal `v` followed by the
project version, for example `v0.3.0rc1` for a release candidate. Confirm the
tag commit, artefacts and environment before approving the Trusted Publishing
job. Verify both published digests, provenance and an index installation after
publication.

## Recover an interrupted attempt

Rerun the same tag without moving it. Each tag has one active run and one
pending retry. A newer retry can replace a pending retry. It cannot interrupt
an active upload. Wait for the active run to finish before submitting another
retry if each attempt needs its own result. The pinned workflow validators
reject the extended queue option, so this follows the same concurrency policy
as Cuprum.

The CLI reports one bounded outcome per invoked phase, for example
`release phase=ensure-draft outcome=failed`. Phase names are fixed and outcomes
exclude external diagnostics. Inspect the separate error message to identify
the failed check. A public release requires manual inspection. The workflow
refuses to modify it, even on a retry. Only the expected distribution pair and
run-specific Sigstore bundles are allowed on a draft. The workflow checks this
inventory before uploads and again before publication.

Each attempt signs only the wheel and source archive. The draft job verifies
the exact file subject, workflow, tag and commit with GitHub CLI 2.102.0 or
later. It retains each required bundle under its run and attempt number before
adding distribution bytes. PyPI bytes take precedence, followed by verified
GitHub bytes, then this build. A retry may use two different bundles for the
pair. Preserve the draft and all earlier bundles. A missing proof, unexpected
digest or conflict requires investigation. Never replace an asset to force
agreement.

The protected job stages only missing files and uses OpenID Connect (OIDC) with
PyPI attestations. The final job polls the Simple index for up to twelve reads,
reports retry counts and checks both digests and the retained proofs before
publishing the draft. Inspect the failed job and its bounded client diagnostic
before retrying an outage.

## Implementation sources

The release-only dependency group provides Cyclopts and Cuprum for bounded,
allowlisted client calls. The runtime package remains independent. The workflow
and helpers adapt these revisions.

- Falcon-correlate `39c63357c4500ca29a4f458f6bf8156d7b3aee25` supplies the pure
  build, version checks, index decoding, staging and bounded retry logic.
- Cuprum `f43017ccb4fb4b1ad3f6024c807efab40d0687b6` supplies the CLI version
  floor, exact subject checks and source identity constraints.
- FemtoLogging `8d5974f65713ab9f17bbaaf1efd17c15da953955` informs per-file
  evidence matching and delayed publication. Buildlimits verifies the draft
  pair before handing it to the publisher, so an interrupted upload leaves
  recoverable evidence.
