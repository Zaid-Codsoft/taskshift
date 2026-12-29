# Releasing

The version is set in `pyproject.toml`, `src/taskshift/__init__.py` and the
`version` default in `action.yml`. Keep the three equal.

## One-time setup

1. **PyPI trusted publisher.** On pypi.org, open *Your account > Publishing >
   Add a new pending publisher* and fill in:
   - PyPI project name: `taskshift`
   - Owner: `Zaid-Codsoft`
   - Repository name: `taskshift`
   - Workflow name: `publish.yml`
   - Environment name: `pypi`
2. **GitHub environment.** In the repository, open *Settings > Environments >
   New environment* and create `pypi`.

## Each release

1. Check that CI is green on `main`.
2. Update `CHANGELOG.md`.
3. On GitHub, open *Releases > Draft a new release*:
   - Tag: `v1.0.0` (create it on `main`)
   - Title: `taskshift 1.0.0`
   - Notes: the changelog section for the version
   - Tick *Publish this Action to the GitHub Marketplace* and pick the
     categories (Code quality, Utilities).
4. Publish. The `Publish` workflow builds the package and uploads it to PyPI.
5. Move the major tag so `uses: Zaid-Codsoft/taskshift@v1` picks up the release:

   ```console
   git tag -f v1 v1.0.0
   git push -f origin v1
   ```

6. Check: `pip index versions taskshift` shows the new version, and
   `pipx run taskshift --version` prints it.
