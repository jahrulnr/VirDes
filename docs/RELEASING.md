# Releasing

A release is one version of the desktop image for `linux/amd64` and `linux/arm64`, and the
same version of the [launcher](LAUNCHER.md). Only a maintainer releases, by pushing a tag. The workflow is
[`.github/workflows/release.yml`](../.github/workflows/release.yml).

No version is published yet. The registry in the workflow is GitHub's, `ghcr.io`.

## Run a released version

It needs `compose.yaml` and nothing else from this repository:

```bash
export VIRDES_IMAGE=ghcr.io/jahrulnr/virdes:0.2.0
docker compose up -d --no-build
curl -s http://127.0.0.1:3000/api/v1/health   # reports "version": "0.2.0"
```

To be certain of the exact image, use the digest from the release notes instead of the
version: `ghcr.io/jahrulnr/virdes@sha256:…`. Set your own passwords and tokens
as for a local build. Without `VIRDES_IMAGE`, Compose uses the image that you built.

## Steps

1. Run the **Release** workflow by hand on `main` (Actions → Release → Run workflow). This
   builds and smoke-tests both architectures on real machines, starts the launcher on
   Linux, macOS, and Windows, and publishes nothing.
2. Push a tag. `v0.2.0` publishes version `0.2.0`:

   ```bash
   git tag v0.2.0
   git push origin v0.2.0
   ```

3. Only after the first release: open the package page on GitHub and set its visibility to
   public. GitHub creates it private.
4. Copy the digest from the run summary into the release notes. The summary also shows the
   compressed size of each architecture.

## What the workflow does with a tag

```mermaid
sequenceDiagram
    participant M as Maintainer
    participant W as Workflow
    participant R as ghcr.io
    M->>W: push tag v0.2.0
    W->>W: unit, Go, web, and static tests
    W->>R: does 0.2.0 exist already?
    Note over W: stop if it does
    par amd64 machine and arm64 machine
        W->>W: build, smoke test
        W->>R: push the tested image as 0.2.0-amd64 or 0.2.0-arm64
    end
    W->>R: join both as 0.2.0
    par amd64 machine and arm64 machine
        W->>R: pull 0.2.0, start it from compose.yaml alone
        W->>W: check health
    end
    W->>W: attach the launcher to a GitHub release
    opt PUBLISH_NPM, PUBLISH_PYPI
        W->>W: publish the launcher to npm and PyPI
    end
```

A failed run can leave `0.2.0-amd64` or `0.2.0-arm64` behind, but not `0.2.0`. A published
version is never replaced; fix the problem and release the next one. There is no `latest`
tag, so that nobody depends on an image that changes.

## The launcher on npm and PyPI

`make packages VERSION=0.2.0` writes everything to `dist/packages`: one program for each
system, one npm package with all of them, and one Python wheel for each system. They only
carry the program; there is no install script and no second implementation.
`tests/package-check.py` starts them through `npx`, `uvx`, and directly.

The launcher starts the image of its own version, so the image goes first. A tag always
creates the GitHub release. npm and PyPI stay off until the maintainer has set them up
once. The workflow then signs in with its GitHub identity, and no password or token is
stored.

**PyPI**

1. Add a [pending publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
   for the project `virdes`: owner `jahrulnr`, repository `virdes`, workflow `release.yml`.
2. On GitHub, set the repository variable `PUBLISH_PYPI` to `true` (Settings → Secrets and
   variables → Actions → Variables).

**npm** accepts a trusted publisher only for a package that exists, so the first version is
published by hand:

1. Release the tag without `PUBLISH_NPM`. Then download the npm package from the run's
   artifacts and publish it: `npm login`, `npm publish ./virdes-0.2.0.tgz`.
2. Add the [trusted publisher](https://docs.npmjs.com/trusted-publishers) in the settings of
   the package: the same owner, repository, and workflow.
3. Set the repository variable `PUBLISH_NPM` to `true` shortly before the next release. npm
   is reported to drop a new publisher that is not used within two days.

A published version can never be replaced there either.

## Try it without a registry account

```bash
docker run -d --name virdes-registry -p 127.0.0.1:5000:5000 registry:2
docker build --build-arg VIRDES_VERSION=0.0.1 -t 127.0.0.1:5000/virdes:0.0.1 .
docker push 127.0.0.1:5000/virdes:0.0.1
tests/pull-check.sh 127.0.0.1:5000/virdes:0.0.1
docker rm -fv virdes-registry
```
