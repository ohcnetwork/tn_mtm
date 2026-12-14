# Care Tamil Nadu

This Care plug loads local government organizations and facilities for Tamil Nadu. It also manages households and their patient memberships. A household belongs to one Care organization. Its address is the only required field in the request body. The organization comes from the URL and cannot be changed through the household API.

## Load local government organizations

Run these commands from the Care checkout with the plug installed and migrations applied.

```sh
python manage.py import_tn_lsg --dry-run
python manage.py import_tn_lsg
```

The first command validates the bundled [Tamil Nadu LGD snapshot](care_tn/data/tamil_nadu_lsg.csv) without accessing the database. Use `--csv PATH` for a replacement in the same parent-first format. The second command imports the snapshot under the **LSGD** government root, creating it if needed. To provision the separate **Revenue** and **Health** roots too, run `python manage.py create_tn_organization_roots`.

| Area | Path below LSGD |
| --- | --- |
| Rural | District → Block Panchayat → Grama Panchayat → electoral ward, displayed as Habitation N |
| Urban | District → Corporation, Municipality or Town Panchayat → electoral ward with its original urban label |

The December 2026 snapshot includes 38 districts, 397 unions, 12,571 Grama Panchayats, 650 urban bodies and 111,490 ward rows. The total is 125,147 organizations including the root. It retains 93 Grama Panchayats and one Town Panchayat with no ward data, and four unions without linked Grama Panchayats. No children are invented. The numbered rural labels do not identify named settlements.

The importer preserves LGD identifiers in `metadata.care_tn_geography`. Examples include `lgd:district:570` for Cuddalore and `lgd:body:6425` for Annagramam. The six Sozhanganur ward numbers with paired source codes retain both codes. The import is transactional and preserves UUIDs, local display names and unrelated metadata on reruns. A conflicting parent, ambiguous match or deleted record stops the import. The old 2019 street snapshot and command have been retired. Existing trees, households and memberships stay in place. Existing installations should review their organization links before switching to LSGD.

Rebuild the snapshot from [Care's audited data](https://github.com/ohcnetwork/care/tree/515af3eb49e75257fc219b5321b1582a70edacac/data/tn_lsg), which combines the 14 December 2026 LGD export with rural ward records from 8 December. Run this from the plug checkout.

```sh
python scripts/build_lsg_csv.py /path/to/care/data/tn_lsg care_tn/data/tamil_nadu_lsg.csv
```

## Create Annagramam facilities

The bundled [facility register](care_tn/data/annagramam_facilities.csv) includes the 29 named Health Sub-Centres from the Annagramam pilot's HSC Mapping sheet. The five Nellikuppam sectors are excluded. Use `--csv PATH` to supply a reviewed UTF-8 CSV with the same columns. The first dry run checks the file and extension schema. The second also checks the user, geographic links and existing facilities.

```sh
python manage.py import_tn_facilities --dry-run
python manage.py import_tn_facilities --dry-run --created-by YOUR_CARE_USERNAME
python manage.py import_tn_facilities --created-by YOUR_CARE_USERNAME --mapping-csv hsc_ids.csv
```

Use an active Care account with permission to create facilities. Care makes this account the administrator of each new facility. The optional mapping file must be a new path. It lists `facility_slug`, `facility_uuid` and `status`. Join other records on the slug, for example `tn-annagramam-hsc-aviyanur`. Keep the slug stable even if spelling changes. The PHC slug is a reference only. This command does not create PHCs or assign patients.

Care stores the import metadata in the facility's `extensions` field. If a deployment specifies a restrictive `CORE_EXTENSIONS_FACILITY_WRITE` schema, check that it allows these keys. The two slug columns must match the JSON.

```json
{"core":{"slug":"tn-annagramam-hsc-aviyanur","facility_kind":"HSC","phc_slug":"tn-annagramam-phc-oraiyur"}}
```

Care has no dedicated HSC type, so the CSV uses `Other` with `facility_kind` set to `HSC`. Facilities start with public listing disabled and no declared features. The pilot describes catchments and omits verified site addresses. The register uses locality-level addresses and links to Cuddalore district using `geo_key`. Supply a more precise LSG key when confirmed. PIN codes and phone numbers are blank. The command calls Care's model save method, which permits an unknown PIN and provisions the administration organization. The standard API requires an integer PIN.

The command creates missing facilities in one transaction and reuses matching facilities without changing their details or granting new permissions. A duplicate name or slug, conflicting identity, inactive record or missing geography stops the batch. To change existing facilities, use Care's normal editing workflow.

## Install in Care

Install this Python package into the Care environment and register it with `ADDITIONAL_PLUGS` in both the API and Celery processes. For a local editable installation, substitute the absolute path to the plugin repository:

```sh
python -m pip install -e /path/to/care_tn
export ADDITIONAL_PLUGS='[{"name":"care_tn","package_name":"/path/to/care_tn","version":"","configs":{}}]'
python manage.py migrate
python manage.py sync_permissions_roles
```

Merge the plug entry with any existing `ADDITIONAL_PLUGS` entries. For a deployment, use the package or Git URL installed by that deployment. The plug was developed against Care `31c18d017c672628cf07013299935abb6cef3696`.

## Organization roles

| Permission slug | Access |
| --- | --- |
| `can_view_tn_households` | List and view households and their visible patients |
| `can_manage_tn_households` | View, create, edit and delete households, and add or remove patients |
| `can_lookup_tn_households_by_aadhaar` | Look up and import a PDS household by Aadhaar or ration card in a government organization |

The upgrade grants household viewing to all active existing roles, including custom roles. `sync_permissions_roles` keeps the grant on built-in roles and grants household management and PDS lookup to **Administrator**. Care already grants this role `can_list_patients` and `can_create_patient`, which PDS imports also require. Assign roles in the household's organization or one of its ancestors. Grant these permissions to custom roles responsible for the same tasks.

The patient list and membership operations also apply Care's patient list visibility. A patient can be added if their geographic organization or a current explicit organization assignment is in the household's organization or a descendant. The patient list applies that same affiliation check each time it is read. A patient may be linked to more than one household.

## Organization household stats

`POST /api/care_tn/households/stats/` accepts `{"organization_ids": ["<Care organization UUID>"]}` with up to 200 organization UUIDs. Each result has `organization`, `total`, `verified`, `not_verified`, and `not_visited` and includes households at that organization and all levels below it. A household tagged both **Address verified** and **Visited, not verified** counts as verified.

Care returns results for organizations the caller can view or manage, including zero totals for accessible organizations with no households. The endpoint groups households once per owning organization and adds those counts to requested ancestors. Apply the migration to install the PostgreSQL index on organization ancestry.

## Facility households

`GET /api/care_tn/facilities/{facility_id}/households/` lists the households linked to a Care facility. It returns the same paginated household records and accepts the same `address`, `visit_status` and `tag` filters as the organization household list. A `tag` matches households in any organization with that label.

A facility's households can belong to several organizations. The list includes a household only when the caller has `can_view_tn_households` or `can_manage_tn_households` in its organization or one of its ancestors. Facility roles alone do not grant access. An unknown or deleted facility returns 404.

## API

All paths are relative to `/api/care_tn/organizations/{organization_id}/households/`. Every path identifier is a Care UUID. The collection lists households owned directly by the selected organization.

| Method | Relative path | Request and result |
| --- | --- | --- |
| GET | `./` | Paginated household list |
| POST | `./` | `{"address":"12 Market Street"}` → 201 |
| GET | `{household_id}/` | Household details |
| PUT, PATCH | `{household_id}/` | Update the address |
| DELETE | `{household_id}/` | Soft-delete the household → 204 |
| GET | `{household_id}/patients/` | Paginated list of visible members |
| PUT | `{household_id}/patients/{patient_id}/` | Add a member → 204 |
| DELETE | `{household_id}/patients/{patient_id}/` | Remove a visible member → 204 |
| POST | `import-nhm/` | Preview or apply an NHM address import |
| POST | `lookup-aadhaar/` | Preview a PDS household using one member's Aadhaar |
| POST | `lookup-ration-card/` | Preview a PDS household using its 12-digit ration card number |
| POST | `import-pds/` | Save the reviewed PDS household and its members together (`import-aadhaar/` also remains available) |

The list endpoints accept `limit` and `offset` and return `{"count": ..., "results": [...]}`. Household records contain `id`, `organization`, `facility`, `address`, `tags`, `latitude` and `longitude`. The `facility` is a Care facility UUID or `null`. The API returns it but does not change it. Scripts set `Household.facility` directly. Patient summaries contain `id`, `name`, `gender`, `year_of_birth` and the PDS `relationship` when available.

The household list also accepts `address` for case-insensitive address search and `visit_status` with `not_visited`, `not_verified`, or `verified`. Search and status filters apply before pagination within the selected organization. Households with both visit tags count as verified in lists and stats.

Membership writes take no request body and can be retried. Adding a patient who is unavailable to the caller returns 404. Removing an absent or invisible member returns 204.

### Household tags

Open the organization's **Households** tab to view labels, filter by a label, or edit tags if you have `can_manage_tn_households`. Households begin with an empty list.

`POST`, `PUT` and `PATCH` accept an optional `tags` array of labels up to 100 characters each. Use `PATCH` to update the tags by themselves:

```json
{
  "tags": ["Follow-up", "Visited"]
}
```

A supplied array replaces the current tags. Send `{"tags":[]}` to clear them. Omitting the field on update preserves the current tags. Tags are shared within the household's organization, with the first saved spelling used for case-insensitive matches. Use `?tag=Follow-up` on the household list to match a complete label regardless of case.

### Household coordinates

Staff with household management access can save the location from the **Households** tab. The household write API accepts optional top-level coordinates in decimal degrees:

```json
{
  "latitude": "8.714500",
  "longitude": "77.756700"
}
```

Latitude is between −90 and 90 and longitude is between −180 and 180. Coordinates are stored as a pair and returned as decimal strings. For a household with no location, supply both values. Set both to `null` to clear a saved point. Address-only creates and NHM imports start with both values unset.

## Import household addresses from NHM

In **MTM survey**, open the destination village or habitation and choose **Import households from a ration shop**. Enter the ration-shop code, preview the record counts, then confirm to create household address records directly under the selected organization. The village is the Care destination. The shop code determines which addresses NHM returns. Use the Aadhaar lookup within an imported household to add its members.

Set `NHM_USERNAME` and `NHM_PASSWORD` in the **Care API service** environment for UI imports. Use the same optional `NHM_JWT_SECRET` described below. Care superusers can import any shop. Other staff need `can_manage_tn_households` for the target organization and a shop assignment in the backend's `NHM_ORGANIZATION_SHOPS` JSON configuration. Use the exact target Care organization UUID as the key and an array of its NHM shop codes as the value:

```json
{
  "363ecf4e-69fd-4f74-966d-441d3d729b48": ["EXAMPLE01"]
}
```

`POST import-nhm/` accepts `ration_shop_code`, optional `district_id`, `taluk_id` and `village_id`, and `dry_run` (defaults to true). Care omits unset location filters from the NHM request. The response contains `fetched`, `created`, `skipped` and `dry_run`. In a preview, `created` is the number of households that would be created. Confirmation retrieves the current NHM result using the same filters. Care records the confirming staff user on newly created households.

### Run from the command line

Run `python manage.py migrate care_tn` after upgrading the plug. Set `NHM_USERNAME` and `NHM_PASSWORD` in the environment of the process running the command. The integration assumes HTTP Basic authentication. It sends a POST to the documented NHM HTTPS endpoint and decodes the response locally.

```sh
python manage.py import_nhm_households \
  --organization "$CARE_ORG_UUID" \
  --ration-shop-code "$RATION_SHOP_CODE" \
  --dry-run
```

The organization UUID is the Care organization that should own the imported households. Optional `--district-id`, `--taluk-id`, and `--village-id` values belong to NHM's API. The command sends only the location IDs you provide. Confirm the dry-run counts, then omit `--dry-run` to apply the import.

In the local Compose workspace, pass exported credentials to the backend command by variable name:

```sh
./.agent/compose.sh exec -e NHM_USERNAME -e NHM_PASSWORD backend \
  python manage.py import_nhm_households \
  --organization "$CARE_ORG_UUID" \
  --ration-shop-code "$RATION_SHOP_CODE" \
  --dry-run
```

If NHM supplies its HS256 signing key, set `NHM_JWT_SECRET` in the command environment. For Compose, also pass `-e NHM_JWT_SECRET`. With only the username and password, the command relies on HTTPS server certificate verification for the origin and integrity of the response and decodes the JWT as a data envelope. The command validates the documented household list and rejects an invalid response before it writes households.

NHM supplies addresses without household IDs. The importer deduplicates imported addresses within an organization by Unicode, case, and whitespace normalization. It preserves the original spelling, treats an address changed by NHM as a new record, and leaves existing household records and patient memberships intact. A repeated address can represent more than one actual household. The command reports counts and keeps credentials, tokens, and addresses out of its output.

## Import one household from PDS

In **MTM survey**, start a new household or open an existing one. Enter a 12-digit ration card number or the Aadhaar of any family member, review the address and member list, and confirm. Supply any missing date of birth, gender, or contact number required for Care registration. An existing household keeps its address unless staff choose to replace it. Both lookup methods identify the family by the card number returned by PDS. When the lookup methods supply different member identifiers, an unambiguous exact name, date-of-birth and phone match can reuse a Care record linked to that household.

Set the following in the Care API environment, then run `python manage.py migrate` and `python manage.py sync_permissions_roles`.

| Setting | Value |
| --- | --- |
| `PDS_USERNAME`, `PDS_PASSWORD` | Credentials issued for the SFDB PDS endpoint |
| `PDS_DEPARTMENT` | Department code issued for those credentials. Defaults to `rcs`. |
| `PDS_JWT_SECRET` | HS256 signing key if the provider supplies it. Otherwise the service verifies the HTTPS connection and decodes the JWT as a data envelope. |
| `PDS_IDENTITY_KEY` | A stable, randomly generated secret of at least 32 characters, shared by API instances. It keys the source identifiers used to recognize repeat imports. |
| `PDS_RATION_CARD_DEPARTMENT` | Optional department override for the ration-card endpoint. Defaults to `nhm`. |
| `PDS_RATION_CARD_USERNAME`, `PDS_RATION_CARD_PASSWORD` | Optional pair for ration-card access. When unset, Care uses `PDS_USERNAME` and `PDS_PASSWORD`. |
| `PDS_RATION_CARD_JWT_SECRET` | Optional signing key override for the ration-card endpoint. Defaults to `PDS_JWT_SECRET` if configured. |

Care checks staff permissions on the selected government organization. A lookup can return a household from any area covered by the provider credentials. Confirmation saves the household in the selected Care organization.

`POST lookup-aadhaar/` accepts a string `aadhaar`. `POST lookup-ration-card/` accepts a string `ration_card_number`. Both accept an optional `household_id` and return a whole-family preview with a 10-minute token tied to the staff user and organization. `POST import-pds/` accepts the `token`, optional `address` and coordinate pair, and optional `phone_number` for a shared contact. Missing member details can be supplied in `member_details` with a zero-based `index` and the required `gender`, `date_of_birth` or `phone_number`. Confirmation saves the household and membership in one transaction.

The lookup identifier travels in the request body to Care, then in the URL path required by PDS over HTTPS. Ration-card lookups use the SFDB `/pdsdata/` endpoint on port `8443`. Keep URL logging for the PDS paths disabled on outbound proxies. The raw Aadhaar, provider response and ration-card number are excluded from Care's stored records and API responses. Only the normalized preview goes into the shared API cache for the token lifetime.

### Troubleshoot provider failures

NHM ration-shop import and the two PDS lookup methods call separate endpoints on the same SFDB host. For a `502` from Care, check the response `detail` and `code`, or search the API logs for `Household provider failure`. The diagnostic distinguishes network, TLS, timeout, upstream HTTP status, response format and signature failures. For a `503`, check the specified Care API configuration or the preview cache. The diagnostic reports the failure category and upstream HTTP status where available. For NHM, the dry-run command above can also be run inside the deployed API container to check its network and configuration.

## Patient primary facility

The plug stores one primary facility per patient in `care_tn.PatientPrimaryFacility`. The API only reads these records. Scripts write them, for example:

```python
PatientPrimaryFacility.objects.update_or_create(
    patient=patient, defaults={"facility": facility}
)
```

`GET /api/care_tn/people/` lists patients with their primary facility and returns `{"count": ..., "results": [...]}`. Each record contains `id`, `patient`, `facility` and `tags`. The patient summary contains `id`, `name`, `gender` and `year_of_birth`. The facility is its Care UUID. The tags are the labels of the patient's Care tags, including tags specific to that facility.

| Query parameter | Effect |
| --- | --- |
| `facility` | Facility UUID |
| `patient` | Patient UUID |
| `tags` | Patient tag UUID. Repeat the parameter to filter by more than one tag. Both instance and facility tags match. |
| `tags_behavior` | `any` (default) or `all` |
| `ordering` | `created_date` or `modified_date`, with a `-` prefix for descending. The default is the most recently changed record first. |
| `limit`, `offset` | Pagination |

The list includes only patients the caller can list in Care. That access comes from `can_list_patients` in the patient's organization or one of its ancestors, or a direct patient assignment. Records whose patient or facility is deleted are omitted. `GET people/{id}/` returns one record when Care lets the caller view the patient. Otherwise it returns 404.

## Tests

Run the focused suite from Care with this plug registered and a separate PostgreSQL test database:

```sh
python manage.py test care_tn.tests
```
