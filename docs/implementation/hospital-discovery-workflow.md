# Hospital discovery workflow

Status: implemented prototype, updated 2026-11-20. Google/OSM geo providers are implemented;
live provider acceptance and tenant enablement remain pending.

## Scope

Find hospitals within **10 km straight-line distance** of **CGST Audit, Mudit Square, Plot No. 24, Sector 32, Gurugram, Haryana, India**. The onboarding checklist is outside this workflow. There are no specialty, service, or partnership requirements.

The landmark and hospital coordinates must be resolved before applying the radius. Fixture coordinates are illustrative and must be re-resolved before live distance claims.

## Inputs

- `landmark`: name/address and resolved coordinates.
- `radius_km`: 10 for the agreed search.
- `area`, `city`, `country`: optional location context.
- `max_results`: bounded result limit, default 20.

The prototype accepts these parameters as JSON serialized into the existing run's `input.message`.

## Workflow

1. Resolve the landmark and search for hospitals nearby using general hospital queries.
2. Verify hospital names and branch addresses using public sources; resolve branch coordinates.
3. Deduplicate listings, keep distinct branches separate, and calculate straight-line distances.
4. Return hospitals within the radius, ordered by distance. Hold unresolved locations for review and exclude locations outside the radius.

## Output

Return hospital name, branch, address, website/source URLs, and distance. Leave unavailable details null. Report partial coverage when search limits or budgets are reached; a bounded search is not a complete census.

No hospital contact or onboarding assessment is part of discovery.

## Implementation map

| Piece | Location |
|---|---|
| Models and geographic filter | `src/agent_hub/hospital/` |
| Tools | `geo.geocode`, `geo.nearby_places`, `geo.distance_km`, `hospital.filter_shortlist` |
| Research specialist | `config/agents/hospital-research-assistant.yaml` |
| Consolidator | `config/agents/hospital-consolidator.yaml` |
| Agent workflow (prototype) | `config/agents/hospital-discovery-workflow.yaml` |
| Direct workflow (Google/OSM places ± web) | `config/workflows/hospital-finder.yaml` |
| Google API client | `src/agent_hub/tools/providers/google_maps.py` |
| Example search input | `config/fixtures/hospital_landmark_gurgaon.json` |
| Synthetic output example | `config/fixtures/hospital_discovery_mock_response.json` |

## Grants and egress

For `hospital-finder` and the agent prototype, grant role `hub.tool_invoker` (or the calling agent) `geo.*` and `hospital.*` via the grants API. `geo.*` covers `geo.nearby_places`. Callers also need the `geo:read` scope (on `hub.user` in the default role map) plus `tools:invoke`. Google (`maps.googleapis.com`, `places.googleapis.com`), Overpass (`overpass-api.de`) and Nominatim are public HTTPS hosts; the egress guard allows them without `HUB_EGRESS_ALLOW_PRIVATE`.

## Google setup and provider selection

Enable **Geocoding API** and **Places API (New)** in a billing-enabled Google Cloud project. Restrict the
key to those APIs and your server's outbound IP addresses. Google Search is not used by the geo tools.

Store the key with `PUT /v1/tool-credentials/geo_google`, using the existing gateway service token and
tenant admin identity headers. The validated request body is:

```json
{"kind":"api_key","secret":{"value":"<GOOGLE_MAPS_API_KEY>","header":"X-Goog-Api-Key"}}
```

The existing store encrypts the secret; the executor decrypts it on use. Both geo tools declare only
`geo_*` credential access. Keys are never accepted as tool arguments or included in tool outputs/audit
details. Google requests pin the two API hosts and disable redirects.

Add this section to the tenant's existing settings through the settings API (which replaces the whole
settings document; preserve its other settings):

```yaml
geo:
  provider: google          # google | osm; omit/null to auto-select from credential metadata
  fallback: osm             # osm | none; Google errors/empty results can fall back to OSM
  credential_ref: geo_google
  region: in               # two-letter region bias, not a language code or country restriction
```

Defaults are an unset provider, `fallback: osm`, `credential_ref: geo_google`, and `region: in`.
Auto-selection chooses Google only when that credential exists for the tenant; otherwise it chooses
OSM. `provider: osm` avoids Google requests. Both tools also accept an optional per-call `provider`
override. Explicit Google without a usable key falls back when allowed, otherwise it returns
`TOOL_CREDENTIAL_MISSING`. Cancellation, blocked egress and exhausted deadlines are never bypassed.

`geo.geocode` retains `query`, `results`, and `provider` (`google` or legacy `nominatim`), adding
`provider_used`, `fallback_used`, and `approximate`. Google hits include `place_id`, `location_type`,
and `approximate`. The country filter remains independent of the region bias. After empty results,
the tool tries the other allowed provider, then drops up to two leading comma-separated address
components, retaining at least two components. A shortened-address match is marked approximate; it is
an area-level fallback and should be checked before making precise radius claims.

`geo.nearby_places` retains the `places`/`count`/`truncated` output, adding `provider_used` and
`fallback_used`. Places are `BranchCandidate` records with contact details, straight-line distance,
original Google Maps/source URLs and supplied third-party `attributions`.

- Plain hospital/clinic searches use Nearby Search with a circle up to 50 km and a cap of 20 places.
- A nonblank `query` uses Text Search, paging at most three times and fetching at most 60 raw results
  (or `max_results`, whichever is smaller). Duplicates, invalid records, non-operational businesses,
  wrong facility types and results outside the circle are removed, so fewer results may be returned.
- Hospitals map to `hospital`; clinics map to `doctor` and `medical_clinic`. Google has no
  `nursing_home` filter, so nursing-home requests use natural-language Text Search.
- Text Search's circle is a bias; the local haversine filter enforces the requested radius. Every
  Google field-mask path has a `places.` prefix; Text Search also requests `nextPageToken`.
- `truncated` reports a reached Nearby/Text Search cap or an unconsumed Text Search page token. Neither API
  provides a complete hospital census. OSM fallback does not apply the specialty query.

Google permission/key errors map to `TOOL_CREDENTIAL_MISSING`; quota errors and upstream 5xx/timeouts
are retryable tool failures. The fallback setting applies to errors and empty usable result sets.

Google responses deliberately bypass the executor-local tool cache. The proposed 24 h/1 h caching of
full responses is not supported by [Google's Places policies](https://developers.google.com/maps/documentation/places/web-service/policies).
OSM retains its tenant-scoped caches (geocoding 24 h, nearby 1 h). The Hub's existing tool/run history
still persists returned results; deployment must account for applicable Google content retention and
display requirements, including Google Maps and supplied third-party attribution. This integration
does not change the platform's history retention policy. Phone/website fields affect the billed SKU;
see [Google's field/SKU table](https://developers.google.com/maps/documentation/places/web-service/data-fields).

## Running the prototype

1. Sync platform agent/tool versions through the existing migrate command, and enable the workflow, researcher, and consolidator for the tenant.
2. Configure web-provider credentials and grant the required web, `geo.*`, and `hospital.*` tool permissions.
3. Submit an async job to `platform:hospital-discovery-workflow` with the example search brief in `input.message`, or invoke the direct workflow `hospital-finder` (`sources: ["places"]` by default; add `"web"` for research). Existing `sources: ["osm"]` calls remain supported and explicitly use Overpass for discovery. Selecting both `places` and `osm` queries both sources and merges their results. Set `provider: osm` to avoid Google for geocoding as well.

```json
{
  "landmark": {
    "label": "CGST Audit, Mudit Square, Plot No. 24, Sector 32, Gurugram, Haryana, India"
  },
  "radius_km": 10,
  "max_results": 20
}
```

Unit coverage checks general-hospital inclusion, radius exclusion, unresolved coordinates, duplicate merging, source preservation, native tool execution, and agent-spec parsing. Live provider execution has not been verified in this scope update.

For the direct workflow, submit `POST /v1/workflows/hospital-finder/invoke` with:

```json
{
  "input": {
    "landmark": "CGST Audit, Mudit Square, Plot No. 24, Sector 32, Gurugram, Haryana, India",
    "radius_km": 10,
    "max_results": 20,
    "sources": ["places"],
    "provider": "google"
  }
}
```

The workflow forwards `specialty` as the Places `query`. Coverage reports source step statuses,
`provider_used`, `fallback_used`, `geocode_provider`, `centre_approximate`, and `places_truncated`, while
retaining legacy `osm_truncated`. With supplied lat/lon, geocoding is skipped and its coverage fields
are null. The research assistant uses the improved `geo.geocode` without an agent-spec change.

After syncing native tool versions and restarting API/executor services, verify this request with a
tenant key. Expect a Google centre (or explicitly marked fallback/approximation), contact fields when
Google supplies them, and bounded coverage. Unit tests mock all provider HTTP calls; they do not verify
the real CGST address, Google billing/API enablement, or live hospital details.
