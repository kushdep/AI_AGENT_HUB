# Hospital discovery workflow

Status: implemented prototype, updated 2026-11-17. Live geocoding/search-provider acceptance and tenant enablement remain pending.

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
| Tools | `geo.geocode`, `geo.distance_km`, `hospital.filter_shortlist` |
| Research specialist | `config/agents/hospital-research-assistant.yaml` |
| Consolidator | `config/agents/hospital-consolidator.yaml` |
| Workflow | `config/agents/hospital-discovery-workflow.yaml` |
| Example search input | `config/fixtures/hospital_landmark_gurgaon.json` |
| Synthetic output example | `config/fixtures/hospital_discovery_mock_response.json` |

## Running the prototype

1. Sync platform agent/tool versions through the existing migrate command, and enable the workflow, researcher, and consolidator for the tenant.
2. Configure web-provider credentials and grant the required web and `geo:read` tool permissions.
3. Submit an async job to `platform:hospital-discovery-workflow` with the example search brief in `input.message`.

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
