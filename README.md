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

Care can already hold the same LGD tree under another root, such as **Tamil Nadu**. Run `import_tn_lsg --adopt-root ORGANIZATION_UUID` to make that root the LSGD root. The import then matches its children by name and adds the LGD keys instead of creating a second tree. The option refuses a root that is not top-level or active, belongs to another hierarchy, or would compete with an existing LSGD root. Rehearse it on a copy first: every matched organization gains `metadata.care_tn_geography`.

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

A role in a household's facility also covers that household's own pages: its record, edits, deletion and patient membership. Viewing needs `can_view_tn_households` or `can_manage_tn_households` in any of the facility's organizations, and changes need `can_manage_tn_households`. The organization's household list, creating households, imports and PDS lookups still need a role in the organization.

The patient list and membership operations also apply Care's patient list visibility. A patient can be added if their geographic organization or a current explicit organization assignment is in the household's organization or a descendant, and the caller can list them or registered them. A patient added to a household that has a facility takes that facility as their primary facility unless they already have one. The patient list applies that same affiliation check each time it is read. A patient may be linked to more than one household.

## Organization household stats

`POST /api/care_tn/households/stats/` accepts `{"organization_ids": ["<Care organization UUID>"]}` with up to 200 organization UUIDs. Each result has `organization`, `total`, `verified`, `not_verified`, and `not_visited` and includes households at that organization and all levels below it. A household tagged both **Address verified** and **Visited, not verified** counts as verified.

Care returns results for organizations the caller can view or manage, including zero totals for accessible organizations with no households. The endpoint groups households once per owning organization and adds those counts to requested ancestors. Apply the migration to install the PostgreSQL index on organization ancestry.

## Facility households

`GET /api/care_tn/facilities/{facility_id}/households/` lists the households linked to a Care facility. It returns the same paginated household records and accepts the same `address`, `visit_status` and `tag` filters as the organization household list. A `tag` matches households in any organization with that label.

A facility's households can belong to several organizations. A role with `can_view_tn_households` or `can_manage_tn_households` in any of the facility's organizations lets the caller see all of them. Household permissions in a government organization do not grant access to the facility list. A caller without facility access gets 403, and an unknown or deleted facility returns 404.

`POST /api/care_tn/facilities/{facility_id}/households/` registers a household for the facility: `{"organization": "<area UUID>", "address": "12 Market Street"}`, with optional `latitude`, `longitude` and `tags`. The area must be a government organization under the facility's own `geo_organization`, or the request gets 400 on `organization`. The caller needs `can_manage_tn_households` in one of the facility's organizations or in the area. It returns 201 with the household record, its `facility` set to this facility.

`GET /api/care_tn/facilities/{facility_id}/areas/` lists the areas to choose from, for anyone with facility household access. Without `search` it lists the areas that hold the facility's households. With `search` it matches the lowest areas under the facility's own area by their name or their parent's name, areas with the facility's households first. Each area has its `id`, `name`, `households` (the facility's households there) and `parents`, the names of the areas between the facility's area and this one, since ward names repeat.

`GET /api/care_tn/facilities/{facility_id}/households/stats/` counts the same households for the status tabs. It returns `total`, `verified`, `not_verified` and `not_visited`, and `areas` with the same counts per owning organization, including its `organization` UUID and `name`. Areas are sorted by name. A household tagged both **Address verified** and **Visited, not verified** counts as verified.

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
| POST | `{household_id}/patients/` | Register a new person in Care and add them → 201 with the member |
| PUT | `{household_id}/patients/{patient_id}/` | Add a member → 204 |
| DELETE | `{household_id}/patients/{patient_id}/` | Remove a visible member → 204 |
| POST | `import-nhm/` | Preview or apply an NHM address import |
| POST | `lookup-aadhaar/` | Preview a PDS household using one member's Aadhaar |
| POST | `lookup-ration-card/` | Preview a PDS household using its 12-digit ration card number |
| POST | `import-pds/` | Save the reviewed PDS household and its members together (`import-aadhaar/` also remains available) |

The list endpoints accept `limit` and `offset` and return `{"count": ..., "results": [...]}`. Household records contain `id`, `organization`, `facility`, `address`, the PDS details below, `family_head`, `tags`, `latitude`, `longitude`, `modified_date` and `updated_by`. The `facility` is a Care facility UUID or `null`. `updated_by` is the last staff user to save the household, with `id`, `username`, `first_name` and `last_name`, or `null`. The API returns it but does not change it. The facility create endpoint sets `Household.facility`; otherwise imports and scripts set it. Patient summaries contain `id`, `name`, `gender`, `year_of_birth` and the PDS `relationship` when available. Household members also have `instance_tags` and `facility_tags`, rendered like the same fields in Care's patient API: each tag config has its `id`, `display`, `category`, `description`, `priority`, `metadata` (colour and icon), `parent` chain and, when set, `expiry` and `expired`. `facility_tags` holds the tags of the household's facility, or nothing when the household has no facility.

The household list also accepts `address` for case-insensitive address search, `visit_status` with `not_visited`, `not_verified`, or `verified`, and `smart_card_number` for an exact 12-digit card number. The card filter matches the household's keyed hash of the number, so it needs `PDS_IDENTITY_KEY`. Search and status filters apply before pagination within the selected organization. `ordering` sorts by `address` or `modified_date`, with a `-` prefix for descending. The default is the most recently created household first. Households with both visit tags count as verified in lists and stats.

Registering a person takes the body of Care's `POST /api/v1/patient/`; `geo_organization` defaults to the household's area. Care's own checks apply, including `can_create_patient`, and its errors come back unchanged. The patient, the membership and the primary facility are saved together or not at all.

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

In **MTM survey**, start a new household or open an existing one. Enter a 12-digit ration card number or the Aadhaar of any family member, review the address and member list, and confirm. Supply any missing date of birth, gender, or contact number required for Care registration. An existing household keeps its address unless staff choose to replace it.

Both lookups and the bulk import save through the same code, so a family gets the same household, members and links whichever way it arrives. The family is identified by its card number and each member by name and date of birth within the family. The import saves the PDS household details, relationships, Tamil names, family head and smart card identifier. When exactly one facility serves the family's ration shop in the HSC ration shop lookup, a lookup also links an unlinked household to that facility and sets the members' primary facility. Members saved by earlier Aadhaar lookups were keyed by the last four Aadhaar digits. The next import re-keys them when an unambiguous exact name, date-of-birth and phone match finds them, and does not duplicate them. A lookup also needs the smart card identifier from `create_tn_patient_identifiers`, or confirmation returns 503. The lookup keeps the card number in the 10-minute preview cache, not in the preview response.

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

## Bulk import households

`POST /api/care_tn/imports/households/` creates or updates up to 200 PDS households, their member patients, the household's facility, each member's primary facility and each member's smart card identifier. Organizations are named by LGD key (`lgd:body:222320`) or Care UUID, and facilities by `extensions.core.slug` (`tn-annagramam-hsc-aviyanur`) or Care UUID. One payload therefore works on any instance that has run `import_tn_lsg` and `import_tn_facilities`. The `care_import.py` script in the PDS workspace (`mtm-experiments`) builds payloads from PDS data and sends them in batches.

```json
{
  "dry_run": false,
  "move": false,
  "update_address": false,
  "households": [{
    "ref": "any client reference",
    "card_number": "000000000000",
    "organization": "lgd:body:222320",
    "facility": "tn-annagramam-hsc-aviyanur",
    "address": "12 Example Street",
    "village_name": "Example Village",
    "taluk_name": "Example Taluk",
    "district_name": "Cuddalore",
    "ration_shop_code": "16XX001PN",
    "tags": ["PDS import"],
    "members": [{
      "name": "Example Person",
      "name_tamil": "",
      "gender": "female",
      "date_of_birth": "1980-01-15",
      "phone_number": "9876543210",
      "relationship": "Family Head"
    }]
  }]
}
```

| Option | Default | Effect |
| --- | --- | --- |
| `dry_run` | `true` | Do all the work, report it, then roll it back |
| `move` | `false` | Move a household found in another organization. Members whose geographic organization was the old one move with it, and tags are recreated in the new organization |
| `update_address` | `false` | Replace the address of existing households. Staff may have corrected it, so it is kept by default |

Each household is processed and committed on its own, so one failure does not affect the others. The response has a `summary` of status counts and one result per household with its `ref`, `status`, Care `household` UUID and counts of `patients_created`, `members_matched`, `members_updated`, `primary_facilities_set` and `identifiers_set`.

| Status | Meaning |
| --- | --- |
| `created`, `updated`, `unchanged` | Saved. A rerun of the same payload reports `unchanged` |
| `invalid` | The `detail` names the problem, for example an unknown organization, no valid contact number in the family, or two members with the same name and date of birth |
| `forbidden` | The caller lacks import access in that organization, or in the household's current organization when moving |
| `conflict` | The family belongs to a household in another organization (without `move`) or a deleted one, or an existing member's patient is no longer visible |
| `busy` | Another patient registration held Care's patient creation lock for over 10 seconds, or a concurrent import created the same family. Retry the household |
| `error` | A database constraint failed. The `detail` names the constraint. Retrying sends it again |

Households are identified by the keyed hash of the card number, like the PDS lookup screens. A later ration-card lookup in the UI updates the imported household instead of creating another. Members are identified by name and date of birth within the family, and a member without a valid contact number uses the family's first valid number. Aadhaar is never stored. Every PDS import records the smart card number on each member as the **Smart card (PDS)** instance identifier. Anyone who can view the patient can see it. The household keeps only the keyed hash. Existing patients keep their details; only the PDS member's relationship and Tamil name are updated. Tags are added and never removed. Supplied PDS details replace the stored ones. Omitting `facility` keeps the household's facility and `null` clears it. A household can be linked to a facility only through its `ration_shop_code`, which must be mapped to that facility in the HSC ration shop lookup. Otherwise the household is `invalid`. Members get the household's facility as their primary facility.

The caller needs `can_import_tn_households`, `can_create_patient` and `can_list_patients` in each target organization or an ancestor. `sync_permissions_roles` grants the import permission to **Administrator**. `PDS_IDENTITY_KEY` must be set and the smart card identifier must exist, or the endpoint returns 503. Use the same key the instance's PDS lookups use.

`python manage.py create_tn_patient_identifiers` creates the smart card identifier once per instance. It is an active instance-level configuration with system `urn:care_tn:pds:smart-card`, matched by that system on each instance. It is not unique, since a family shares the number, and patient search by it is off. It is not auto-maintained, because Care's patient pages hide auto-maintained identifiers. Staff can therefore edit it, and the next import restores the PDS value. Reruns bring an existing configuration up to date. Care caches identifier configurations in each API process, so restart the API after the command reports `updated`.

`POST /api/care_tn/imports/references/` with `{"organizations": [...], "facilities": [...]}` reports which references resolve on this instance, with their Care UUIDs, and whether `PDS_IDENTITY_KEY` and the smart card identifier are configured. Use it to check a target before importing.

### PDS household details

Households store the PDS `village_name`, `taluk_name`, `district_name` and `ration_shop_code`. `family_head` is the name of the member whose PDS relationship is **Family Head**, or `null` when the card names none. `smart_card_number` is read from that member's **Smart card (PDS)** identifier, or `null` without a family head or identifier. Care recalculates it whenever an import or membership change alters the members. Each PDS member stores its `relationship` and `name_tamil`. The household API returns these fields read-only, and the household patient list adds `name_tamil`. The PDS lookup screens save the same details. A relationship of `NULL` from PDS is stored as blank.

### HSC ration shop lookup

`care_tn.FacilityRationShop` is a through table between Care facilities and `care_tn.RationShop` codes. It records which ration shops each HSC serves. One shop can serve more than one HSC. The plug does not bundle the lookup. Generate it with `care_import.py shops` in the PDS workspace, which derives it from the pilot's PDS Shop Mapping sheet. For Annagramam that gives 76 links between the 29 HSCs and 72 shops. The urban Nellikuppam sectors are not facilities and have no links.

```sh
python manage.py import_tn_ration_shops --csv hsc_ration_shops.csv --dry-run
python manage.py import_tn_ration_shops --csv hsc_ration_shops.csv
```

The CSV has `facility_slug` and `ration_shop_code` columns. Shop codes are stored in upper case. Loading creates missing shops and links and reports existing links as unchanged, so reruns are safe. `--prune` also deletes links of the listed facilities that the file no longer has. Links of other facilities are never touched. Run `import_tn_facilities` first.

`GET /api/care_tn/ration-shops/` lists the links with each one's `facility`, `facility_slug`, `facility_name`, `ration_shop_code`, the number of `households` linked to that facility with that shop code, and `last_household_update`. Filter with `facility` (UUID or slug) and `ration_shop_code`. Use the household counts to see which HSCs and shops are already imported. The endpoint is read-only and needs the same access as the bulk import.

### Set up a new instance

1. Install the plug, then run `python manage.py migrate` and `python manage.py sync_permissions_roles`.
2. Set a stable `PDS_IDENTITY_KEY` of at least 32 characters and restart the API.
3. Load the LGD tree: `python manage.py import_tn_lsg`. If Care's own Tamil Nadu tree is already present, add `--adopt-root` with its UUID.
4. Create the facilities: `python manage.py import_tn_facilities --created-by USERNAME`.
5. Load the HSC ration shop lookup: `python manage.py import_tn_ration_shops --csv hsc_ration_shops.csv`, using the file from `care_import.py shops`.
6. Create the smart card identifier: `python manage.py create_tn_patient_identifiers`.
7. From the PDS workspace, run `care_import.py check`, then `care_import.py push` for a dry run, then `care_import.py push --apply`. Add `--facility SLUG` to import one HSC at a time, and use `care_import.py status` to compare imported households with the bundle per HSC and shop.

## Patient primary facility

The plug stores one primary facility per patient in `care_tn.PatientPrimaryFacility`. Adding a patient without one to a household that has a facility records that facility. Otherwise scripts write them, for example:

```python
PatientPrimaryFacility.objects.update_or_create(
    patient=patient, defaults={"facility": facility}
)
```

`GET /api/care_tn/people/` lists patients with their primary facility and returns `{"count": ..., "results": [...]}`. Each record contains `id`, `patient`, `facility`, `instance_tags` and `facility_tags`. The patient summary contains `id`, `name`, `gender` and `year_of_birth`. The facility is its Care UUID. The tags are rendered like household members' tags; `facility_tags` holds the primary facility's tags.

| Query parameter | Effect |
| --- | --- |
| `facility` | Facility UUID |
| `patient` | Patient UUID |
| `name` | Part of the patient's name, ignoring case |
| `identifier_config`, `identifier` | Patient identifier config UUID and value. Give both. As in Care's patient search, the value must match exactly unless the config enables `retrieve_partial_search`; then every word of the value must appear in the identifier, ignoring case. A facility's identifier config needs `can_read_patient_identifier_config` in that facility, or the request returns 403. An unknown config returns 400. |
| `tags` | Patient tag UUID. Repeat the parameter to filter by more than one tag. Both instance and facility tags match. |
| `tags_behavior` | `any` (default) or `all` |
| `ordering` | `created_date` or `modified_date`, with a `-` prefix for descending. The default is the most recently changed record first. |
| `limit`, `offset` | Pagination |

The list includes only patients the caller can list. That access comes from `can_list_patients` in the patient's organization or one of its ancestors, a direct patient assignment, or `can_list_patients` in any of the organizations of the patient's primary facility. Records whose patient or facility is deleted are omitted. `GET people/{id}/` returns one record when the caller can view the patient. Otherwise it returns 404.

The plug adds the primary facility rule to Care's own patient access, so Care's patient list and patient record follow it too. It overrides `get_filtered_patients` and `can_view_patient_obj` only. Care lets anyone who can view a patient list and open the patient's encounters, so staff with that role can too, as area staff can. Clinical data checked with `can_view_clinical_data`, questionnaire responses and every change to a patient still follow Care's rules.

## Tests

Run the focused suite from Care with this plug registered and a separate PostgreSQL test database:

```sh
python manage.py test care_tn.tests
```
