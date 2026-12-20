# Releasing

Releases go to PyPI from GitHub Actions (`.github/workflows/release.yml`) with Trusted Publishing: PyPI trusts this
repository's workflow through OIDC, so there is no API token or secret anywhere. Nothing has been published yet.

## One-time setup (owner)

1. Sign in at https://pypi.org, open **Your account > Publishing**
   (https://pypi.org/manage/account/publishing/), and fill in **Add a new pending publisher**, tab **GitHub**:

   | Field | Enter |
   |:--|:--|
   | PyPI Project Name | `datasette-enrichments-mollusk` |
   | Owner | `molluskinc` |
   | Repository name | `datasette-enrichments-mollusk` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

   Then **Add**. The project is created on PyPI by the first successful publish.

2. The GitHub environment `pypi` already exists in this repository (Settings > Environments). Optionally add
   yourself as a required reviewer there, so every publish waits for your approval.

3. Make the repository public before the first release: the PyPI page links to it (Source, Changelog, Issues),
   and `datasette install` users will look there. Those links do not open for others while it is private.

4. Before the first release, replace `samples/sample-geocoded-MOCK.db` with a copy geocoded with a real key and
   take the README screenshots (see "Still to do with a real key" in README.md). Not needed for PyPI itself:
   the samples are not in the package.

## Each release

1. Set the version in `datasette_enrichments_mollusk/_version.py` and move the `CHANGELOG.md` entry from
   "unreleased" to the date. Update the tested versions in README.md if CI now tests newer ones. Merge to `main`
   with CI green.
2. On GitHub, **Releases > Draft a new release**, tag `vX.Y.Z` (must equal the version in `_version.py`, or the
   workflow stops), target `main`, and **Publish release**.
3. The **Release** workflow runs the tests, builds the sdist and wheel, checks them, and publishes them to
   https://pypi.org/p/datasette-enrichments-mollusk.
4. Check `datasette install datasette-enrichments-mollusk` in a clean environment.

A version can be published only once; to fix a bad release, publish a new version.

The plugin is listed in the Datasette plugin directory (https://datasette.io/plugins) by the GitHub topic
`datasette-plugin` on a public repository; the topic is already set.
