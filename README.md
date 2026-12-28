# datasette-enrichments-mollusk

[Datasette](https://datasette.io/) enrichments that geocode US addresses, and reverse geocode points, with
[Mollusk Geocoder](https://geocoder.mollusk.io).

- **Mollusk geocoding** (`mollusk-geocode`): address columns in, `latitude`/`longitude` and a status out.
- **Mollusk reverse geocoding** (`mollusk-reverse-geocode`): `latitude`/`longitude` columns in, the nearest
  address out.

Both run as [datasette-enrichments](https://enrichments.datasette.io/) jobs against the rows of a table (or the
rows a filter selects), call Mollusk's bulk endpoints (`POST /v1/geocode/bulk`, `POST /v1/reverse/bulk`) a
batch at a time, and write the results back into new columns of the same table.

## Installation

```bash
datasette install datasette-enrichments-mollusk
# Optional: draws the geocoded rows on a map
datasette install datasette-cluster-map
```

This installs [datasette-enrichments](https://github.com/datasette/datasette-enrichments) and
[datasette-secrets](https://github.com/datasette/datasette-secrets) too.
[datasette-cluster-map](https://datasette.io/plugins/datasette-cluster-map) shows a map above any table that has
`latitude` and `longitude` columns, which are this plugin's default output names.

## API key

The enrichments need a Mollusk Geocoder API key (`mgk_live_...`). Get one at
https://geocoder.mollusk.io/dashboard. Then, in order of preference:

1. **Environment variable** (recommended for servers):

   ```bash
   export DATASETTE_SECRETS_MOLLUSK_API_KEY=mgk_live_...
   ```

2. **Stored secret**: with `DATASETTE_SECRETS_ENCRYPTION_KEY` set, a user with the `manage-secrets` permission can
   save `MOLLUSK_API_KEY` on Datasette's **Manage secrets** page (see
   [datasette-secrets](https://github.com/datasette/datasette-secrets)).
3. **Typed in the form**: if neither is set, the enrichment form has a `MOLLUSK_API_KEY` field. The key is kept in
   memory for that run only; it is never written to the database, the job config or the error log.

A test key (`mgk_test_...`) answers only Mollusk's sample addresses (an invented state, `ZZ`), so use a live key on
real data.

## Try it on the sample database

`samples/sample.db` holds 200 public facilities in Ohio (schools, post offices and city/town halls) from the
USGS National Structures Dataset (see [Sample data](https://github.com/molluskinc/datasette-enrichments-mollusk#sample-data)). The sample files are in the
[GitHub repository](https://github.com/molluskinc/datasette-enrichments-mollusk), not in the package, so clone it first. This is the path the tests drive:

```bash
git clone https://github.com/molluskinc/datasette-enrichments-mollusk.git
cd datasette-enrichments-mollusk
export DATASETTE_SECRETS_MOLLUSK_API_KEY=mgk_live_...
datasette samples/sample.db -m samples/metadata.json --root
```

1. Open the `http://127.0.0.1:8001/-/auth-token?token=...` link that `--root` prints, to sign in as `root`.
2. Open the **facilities** table: http://127.0.0.1:8001/sample/facilities
3. Open the table's actions menu (the cog next to the table name in Datasette 0.65, the **Table actions** button
   in 1.0) and choose **Enrich selected data**.
4. Choose **Mollusk geocoding**.
5. Either pick **Street column** `address`, **City column** `city`, **State column** `state`, **ZIP column** `zip`;
   or pick **Address column (one line)** `full_address` and leave the four split columns as none.
6. Leave the output column names as they are, tick **Send to Mollusk**, and press **Enrich data**.
7. You are taken back to the table with a progress bar. When the job finishes, the table has `latitude`,
   `longitude`, `mollusk_status`, `mollusk_precision`, `mollusk_normalized_address` and `mollusk_geocoded_at`; with
   datasette-cluster-map installed, a map of the facilities is drawn above the table.

For reverse geocoding, open **facility_points** (coordinates only) and choose **Mollusk reverse geocoding**; the
latitude and longitude columns are picked for you.

To enrich only some rows, filter the table first (for example `?kind=School`): the enrichment runs on the rows
the filter selects. A row page's **Enrich this row** action runs it on a single row.

`samples/sample-geocoded.db` shows the result without a key: the same two tables after both enrichments ran on
them against the live Mollusk API. Open it with `datasette samples/sample-geocoded.db -m samples/metadata.json`
(see [Sample data](https://github.com/molluskinc/datasette-enrichments-mollusk#sample-data)).

## Permissions

Running an enrichment needs the `enrichments` permission on the database (and permission to view it). `root`
has it. To let other signed-in users run it (with an authentication plugin such as
[datasette-auth-passwords](https://datasette.io/plugins/datasette-auth-passwords)), grant it in `datasette.yaml`
(Datasette 1.0) or `metadata.yaml` (Datasette 0.65):

```yaml
databases:
  sample:
    permissions:
      enrichments:
        id: [alice, bob]
```

Whoever can run the enrichment can spend the key's records. The database must be writable: a database opened
with `-i` (immutable) or a file Datasette cannot write is refused by the form.

## What is sent to Mollusk

Only the columns you pick: the address column (or the street, city, state and ZIP columns), or the latitude and
longitude columns, of the rows in the run. Nothing else from the row, not its primary key (each item carries a
counter as its id), and no other table. Calls go over HTTPS to `geocoder.mollusk.io` with the key in the
`Authorization` header. The form asks you to confirm this with the **Send to Mollusk** box.

## Mollusk geocoding: options

| Field | Default | |
|:--|:--|:--|
| Address column (one line) | none | The whole address in one column. |
| Street / City / State / ZIP column | none | The address split over columns. Use either the one-line column or these, not both; the street column is required when split. |
| Latitude column, Longitude column | `latitude`, `longitude` | `REAL` |
| Status column | `mollusk_status` | `TEXT`, see below |
| Precision column | `mollusk_precision` | `TEXT`: Mollusk's `accuracy` (`rooftop`, `address_point`, `parcel`, `range`, `street`, `zip`, `city`) |
| Normalized address column | `mollusk_normalized_address` | `TEXT`: the address as Mollusk writes it |
| Geocoded-at column | `mollusk_geocoded_at` | `TEXT`: UTC time of the answer, `2026-12-20T10:00:00Z` |
| Parcel id column (optional) | blank (off) | Enter a name (such as `mollusk_parcel_id`) to store Mollusk's parcel id when an answer has one, `NULL` otherwise. |
| Candidate ids column (optional) | blank (off) | Enter a name (such as `mollusk_candidate_ids`) to store, for `ambiguous` rows, the candidates' ids as a JSON list. |
| H3 cell column (optional) | blank (off) | Enter a name (such as `mollusk_h3`) to store the H3 cell (resolution 15) of the point, 15 lower-case hex digits, for `matched` rows; `NULL` otherwise. |
| Rows already processed | skip rows that already have coordinates | Or skip every row that already has a status (failures are not retried), or process every row again and overwrite. |
| Maximum addresses to send | no limit | Stops the job (as cancelled) once this many addresses have been sent in this run. The form shows the table's row count as an estimate. |
| Send to Mollusk | unticked | Must be ticked. |

Missing output columns are added with the types above. An existing column is reused if its type fits
(`REAL`/`NUMERIC`/untyped for coordinates, `TEXT`/untyped for text); otherwise, or if the name is an input column, a
primary key column, a generated column or used twice, the form refuses it. An output name left blank in the form
falls back to its default.

### Statuses

| `mollusk_status` | When | Coordinates |
|:--|:--|:--|
| `matched` | Mollusk answered `OK` (a point for the house) or `APPROXIMATE` (a street, ZIP or city centre: check `mollusk_precision`) | set |
| `ambiguous` | `AMBIGUOUS`: several addresses fit | `NULL` |
| `no_match` | `NO_MATCH` | `NULL` |
| `invalid_input` | `BAD_ADDRESS` or `UNSUPPORTED` from Mollusk, an item Mollusk refused as `bad_request`, or an empty address (not sent) | `NULL` |
| `error` | Mollusk could not answer this item, the answer had no usable point, or the result for the row's id was missing | `NULL` |

Coordinates are never `0, 0`: an answer without a usable point is stored as `error` with `NULL` coordinates.

## Mollusk reverse geocoding: options

| Field | Default | |
|:--|:--|:--|
| Latitude column, Longitude column | guessed (`latitude`/`lat`, `longitude`/`lon`/`lng`) | Numbers, or numeric text. |
| Prefer an address of the parcel at the point | off | Sends `inside_parcel`: an address of the parcel at the point, else the nearest. |
| Address, Street, City, State, ZIP columns | `mollusk_address`, `mollusk_street`, `mollusk_city`, `mollusk_state`, `mollusk_zip` | `TEXT` |
| Distance column | `mollusk_distance_m` | `REAL`, metres from the point |
| Status column | `mollusk_reverse_status` | as above: `matched`, `no_match`, `invalid_input`, `error` |
| Precision column | `mollusk_reverse_precision` | `nearest_address`, `nearest_street` or `inside_parcel` |
| Reversed-at column | `mollusk_reversed_at` | UTC time |
| Parcel id column (optional) | blank (off) | Mollusk's parcel id when returned (with the parcel option). |
| Rows already processed, Maximum points to send, Send to Mollusk | | as for geocoding; "skip" means rows that already have an address |

A missing, non-numeric or out-of-range coordinate, or exactly `0, 0`, is never sent and never guessed at: the row
gets `invalid_input`. A point with nothing near it (open water) gets `no_match`.

## How a job runs

- **Batches**: 100 rows at a time, one bulk call each. Rows already done (per the overwrite choice) are not sent.
  The same address (ignoring case and spacing) or the same point twice in a batch is sent once.
- **Ids, not order**: every item carries an id, and results are matched to rows by that id. A result with an id
  that was not sent, or that came twice, is ignored; a row whose id did not come back gets `error`.
- **Writes**: one transaction a batch, `UPDATE ... WHERE <primary key> = ?` with bound values (composite keys and
  rowid tables work; table and column names are quoted). Other columns are never touched.
- **Counting**: each address or point Mollusk answers counts as one record of your plan, `no_match` and `ambiguous`
  included; items refused as `bad_request`, rate-limited or failed calls are not counted. See
  https://geocoder.mollusk.io/docs.
- **Rate limits (429)**: the job waits for `Retry-After` and tries again, at most 3 times and at most 60 seconds a
  wait; after that it **pauses**.
- **Records used up (402)**: the job **pauses**. Resume it from the job page (**Enrichment jobs**) once the plan has
  records again; the batch in hand is sent again.
- **Key refused (401, 403)**: the job is **cancelled** with the API's error code (`invalid_key`, `key_revoked`,
  ...). Fix the key and run the enrichment again.
- **Mollusk errors (5xx) and connection failures**: tried once more; then the job **pauses**. A call that timed out
  waiting for its answer is not resent (it may have been answered and counted); the job pauses instead.
- **Items Mollusk could not answer in time** (`not_answered`, `internal`): sent once more in a second call; then
  `error`.
- **Re-running** after a cancel or a pause only sends the rows not done yet (with the default "skip" choice).

Errors are recorded in Datasette's enrichment error log with the row's primary key and a message that holds only an
HTTP status, Mollusk's error code and request id: never an address, a coordinate or a key.

### Plugin configuration

Optional, for pointing at another Mollusk endpoint (an `https://` URL, or `http://localhost`):

```yaml
plugins:
  datasette-enrichments-mollusk:
    base_url: https://geocoder.mollusk.io
```

## Tested versions

CI runs the full test suite on every push against:

| Stack | Datasette | datasette-enrichments | datasette-secrets | Python |
|:--|:--|:--|:--|:--|
| Current stable | 0.65.7 | 0.5.1 | 0.2 | 3.10, 3.11, 3.12, 3.13, 3.14 |
| Latest prerelease (as of 2026-12-20; CI upgrades to the newest each run and weekly) | 1.0a49 | 0.7a0 | 0.3a1 | 3.11, 3.12, 3.13 |

## Sample data

- [`samples/facilities.csv`](https://github.com/molluskinc/datasette-enrichments-mollusk/blob/main/samples/facilities.csv) and [`samples/sample.db`](https://github.com/molluskinc/datasette-enrichments-mollusk/blob/main/samples/sample.db): 200 public facilities in Ohio (80 schools, 70 post offices,
  50 city/town halls) with names and addresses, from the **USGS National Structures Dataset** (The National Map),
  a U.S. Government work in the public domain, fetched **2026-12-20** from
  https://carto.nationalmap.gov/arcgis/rest/services/structures/MapServer by [`samples/fetch_facilities.py`](https://github.com/molluskinc/datasette-enrichments-mollusk/blob/main/samples/fetch_facilities.py).
  `sample.db` is built by [`samples/build_sample_db.py`](https://github.com/molluskinc/datasette-enrichments-mollusk/blob/main/samples/build_sample_db.py) and has two tables: `facilities` (addresses, no
  coordinates) and `facility_points` (the USGS points of the same facilities, coordinates only, for reverse
  geocoding).
- [`samples/sample-geocoded.db`](https://github.com/molluskinc/datasette-enrichments-mollusk/blob/main/samples/sample-geocoded.db): real Mollusk Geocoder results. This plugin (0.1.0) ran both enrichments on a copy
  of `sample.db` through Datasette against the live Mollusk API on **2026-12-20** (Mollusk data release
  `2026m13f`), with the parcel id column turned on for geocoding. Nothing in it was edited by hand. The input is
  the USGS public-domain data above.
  - `facilities` (geocoding): 198 of 200 `matched` (135 `rooftop`, 42 `address_point`, 13 `range`, 4 `parcel`,
    1 `street`, 2 `zip`, 1 `city`), 1 `ambiguous`, 1 `invalid_input`; 178 rows have a `mollusk_parcel_id`.
  - `facility_points` (reverse geocoding of the USGS points): 198 of 200 `matched`, 2 `no_match`; the nearest
    address is a median 10 m from the point.

  Its `about_this_file` table says how it was made. With datasette-cluster-map installed, its tables draw a map.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[test]'
pytest
ruff check . && ruff format --check .
```

The tests never call the network: HTTP goes to `tests/mock_mollusk.py` through an `httpx.MockTransport`, and a key
set in your environment is removed for the run. The integration tests start real enrichment jobs through
Datasette's own routes on a temporary SQLite database and wait for them to finish.

The official `mollusk` Python client is synchronous, so the plugin calls the two bulk endpoints with `httpx`'s
async client directly, following https://geocoder.mollusk.io/openapi.yaml.

Releasing: [RELEASING.md](https://github.com/molluskinc/datasette-enrichments-mollusk/blob/main/RELEASING.md).

## License

MIT. See [LICENSE](https://github.com/molluskinc/datasette-enrichments-mollusk/blob/main/LICENSE). Use of the Mollusk Geocoder service and its data is under its terms of service.
