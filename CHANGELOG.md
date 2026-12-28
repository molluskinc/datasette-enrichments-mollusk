# Changelog

## Unreleased

- Mollusk geocoding: new optional output "H3 cell column" (blank by default, as the parcel column), the last
  output: the H3 cell (resolution 15) of the point, 15 lower-case hex digits, for matched rows.

## 0.1.1 (2026-12-23)

- README only, for the PyPI page: links to repository files are absolute GitHub URLs, and "Try it on the sample
  database" starts with a `git clone`, since the sample files are not in the package.
- Python 3.14 classifier added (CI already tests 3.14).

## 0.1.0 (2026-12-20)

- First release: forward (`mollusk-geocode`) and reverse (`mollusk-reverse-geocode`) enrichments.
- The enrichments are registered whatever is imported first. Importing `datasette_enrichments_mollusk` before
  Datasette had loaded its plugins left them unregistered; the Datasette entry point is now
  `datasette_enrichments_mollusk._hooks`.
- `samples/sample-geocoded.db`: real results of both enrichments on the sample database, made against the live API,
  replacing the mock copy.
