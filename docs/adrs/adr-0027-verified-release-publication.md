# Architectural decision record (ADR) 027: verified release publication

## Status

Proposed for issue #152 on 2026-12-27.

## Date

2026-12-27

## Context and problem statement

Buildlimits publishes a pure-Python wheel and source archive to PyPI and a
GitHub Release. A retry can begin after only one destination received a file.
Publishing from a later build without checking the bytes and provenance could
make the two destinations disagree or lose the evidence that identifies the
source workflow run.

The release implementation adapts three pinned sources:

- [Falcon-correlate at
  `39c63357c4500ca29a4f458f6bf8156d7b3aee25`](https://github.com/leynos/falcon-correlate/commit/39c63357c4500ca29a4f458f6bf8156d7b3aee25)
  supplies pure build and version checks, index decoding, staging, and bounded
  retry logic.
- [Cuprum at
  `f43017ccb4fb4b1ad3f6024c807efab40d0687b6`](https://github.com/leynos/cuprum/commit/f43017ccb4fb4b1ad3f6024c807efab40d0687b6)
  supplies the GitHub CLI version floor, exact attestation subject checks, and
  source identity constraints.
- [FemtoLogging at
  `8d5974f65713ab9f17bbaaf1efd17c15da953955`](https://github.com/leynos/femtologging/commit/8d5974f65713ab9f17bbaaf1efd17c15da953955)
  informs per-file evidence matching and delayed publication.

These revisions are implementation inputs, not dependencies of the installed
runtime package. Release clients stay in the locked `release` dependency group.

## Decision drivers

- Each published file must retain an exact digest and verified provenance.
- Retrying a failed upload must reuse matching bytes and preserve prior proofs.
- PyPI authentication must use a scoped workload identity instead of a stored
  upload token.
- A public GitHub release must not appear until both destinations agree.

## Decision outcome

Use the tag-triggered workflow in `.github/workflows/release.yml` with this
order:

1. Check that the tag exactly matches `[project].version`, and require the
   operator confirmation for the protected publisher environment.
2. Build the source archive and pure-Python wheel from the source archive,
   qualify their package metadata and contents, then attest both files.
3. Create or reuse a GitHub draft. Verify that every distribution file has
   provenance for the exact repository, release workflow, tag, and source
   commit. Reuse matching published bytes and proofs; upload only missing
   assets.
4. In the protected `pypi` environment, publish only files absent from the
   PyPI Simple index with OpenID Connect (OIDC) Trusted Publishing.
5. Re-read both inventories, verify matching digests and retained proofs, and
   only then change the GitHub draft to a public release.

The PyPI publisher is bound to repository `leynos/buildlimits`, workflow
`release.yml`, and environment `pypi`. The GitHub environment must require
review and restrict deployment to protected release tags. The first release
still requires the maintainer to verify package ownership and publisher setup;
the workflow cannot establish account ownership.

Release recovery treats published assets as immutable. For each expected
distribution, use matching PyPI bytes first, then a GitHub asset whose digest
matches, and otherwise the current attested build. Reject conflicting
inventories or unverifiable proofs. Add a missing proof before missing
distribution files. Never pass `--clobber` or replace a file to force the
inventories to agree. Existing run-specific Sigstore bundles remain available
for files already published by an earlier attempt.

## Consequences

The workflow needs the protected GitHub environment and PyPI publisher to be
configured before the first tag. Its publisher job has only `id-token: write`
and `contents: read`; no long-lived PyPI token is stored in repository secrets.
Release steps use the locked tooling dependencies, while the runtime package
remains independent of Cyclopts and Cuprum.

Retries can complete a partial upload without overwriting existing bytes. A
digest conflict, missing proof, or identity mismatch blocks publication and
requires investigation. The release run emits no metrics; workflow logs and
annotations are its diagnostic surface. GitHub CLI 2.102.0 or newer is required
for the provenance verification policy.

## Outstanding decisions

- Accept this ADR after review of the release workflow and its protected
  environment configuration.
- Before the first release, confirm the PyPI publisher binding and environment
  protection on the live repository.
