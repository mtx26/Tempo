# Release a version

The backend and the Home Assistant integration share one version `X.Y.Z` and one release.
A release publishes what the CI of `main` already built and tested: the tag runs no checks and
rebuilds nothing.

1. Set the version `X.Y.Z` in [`backend/pyproject.toml`](../backend/pyproject.toml), run
   `uv lock` in `backend/`, and set the same version in
   [`custom_components/tempo/manifest.json`](../custom_components/tempo/manifest.json). The
   integration's tests fail when the two versions differ.
2. Merge that change into `main` through a pull request, as `main` only accepts commits whose CI
   passed, and wait for the CI of `main` to pass.
3. Tag the merge commit with an annotated tag whose message is the short release notes, and push
   the tag:

   ```bash
   git tag -a vX.Y.Z -m "Short release notes"
   git push origin vX.Y.Z
   ```

The tag's CI ([`ci.yml`](../.github/workflows/ci.yml)) then:

1. checks that the tag matches both versions;
2. checks that the CI of `main` passed on the same commit: it waits while that CI runs, and
   fails if it is cancelled, failed or missing;
3. tags the images of that commit, `sha-<short>`, as `X.Y.Z` and `latest`
   ([container image contract](container-images.md));
4. creates the GitHub release "Tempo X.Y.Z", marked latest, with the tag's message as notes.
   An existing release is left as is.

Deploying the new version is outside this repository; follow the order in
[Upgrading](operations.md#upgrading).
