# Contributing to Thelyn Community

Thelyn is currently developed by the project team. Public pull requests are limited to repository collaborators. We welcome reproducible bug reports, questions, feature requests and documentation suggestions through [GitHub Issues](https://github.com/borle89/thelyn/issues).

## Issues and support

Use the repository’s **Issues** tab. Search existing issues first; include the version or source commit, environment, expected and actual behavior, and steps to reproduce. Describe the use case for a suggestion. Use synthetic examples and remove private data from screenshots and logs. See [SECURITY.md](SECURITY.md) for security issues.

## Pull requests (collaborators only)

- Explain the problem and the proposed change; link the related issue when available.
- Keep changes focused. Include tests and update the documentation for observable behavior changes.
- Use English for issues, pull requests and public documentation.
- Test on a disposable installation or synthetic fixtures, not a production target.
- Contributions are subject to the repository's [AGPL-3.0-only license](LICENSE).

## Local checks

From the repository root with Python 3.11 or later:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests
```

For changes to the Go Agent:

```sh
cd hostagent
go test ./...
```

Some integration tests depend on optional packages, external programs or a configured test environment. Report which checks ran, which were skipped and why. Use the [quickstart](docs/QUICKSTART.md) for a disposable source-build deployment and the [release acceptance guide](docs/CONTAINER-RELEASE.md#public-release-acceptance) for broader verification.
