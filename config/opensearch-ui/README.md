# OpenSearch UI Dashboards

`export.ndjson` is an OpenSearch Dashboards saved-objects export of the web analytics dashboards. Import it under **Dashboards Management > Saved objects > Import**.

The **[Batch] Archive Downloads Monitoring** dashboard counts downloads from each node's data archive, not website browsing. It does this with one dashboard-level filter, **Archive paths (all nodes)**, which is applied to the `pds-weblogs*` index pattern. The filter works on fields already in the indexed events, so changing it does not require reprocessing data.

The **[Batch] CloudFront Egress** dashboard tracks data leaving the PDS through CloudFront, separately from archive downloads. See [CloudFront egress dashboard](#cloudfront-egress-dashboard).

## Importing the export

The dashboards are served by the AWS-hosted OpenSearch UI Application from [o11y-platform](https://github.com/NASA-PDS/o11y-platform/blob/main/terraform/README.md#phase-8---opensearch-ui-application), which uses IAM sign-in and workspaces. Import is a manual step in the UI.

1. Sign in to AWS with a role that is an admin or collaborator on the workspace, and get the application URL:

   ```bash
   CDS_INFRA_DEPLOY_DIR="<path-to-cds-infra-deploy>"
   VENUE="<dev|test|prod>"
   cd "${CDS_INFRA_DEPLOY_DIR}/venues/${VENUE}/o11y-platform/opensearch-ui"
   terragrunt output -raw application_endpoint
   ```

2. Open the URL and the workspace that holds the web analytics dashboards.
3. Open **Dashboards management** > **Saved objects** and choose **Import**.
4. Select `export.ndjson` and, when prompted, the data source named after the OpenSearch domain.
5. Choose to overwrite existing objects when asked about conflicts. The objects keep their IDs, so an import replaces the dashboards and visualizations in place and does not duplicate them.
6. Open each dashboard and confirm that its panels load.

### Import with the API

The application exposes the Saved Objects API under each workspace, signed with SigV4 (service `opensearch`). The calling role must be a workspace collaborator with **Read and write** or **Admin**. Requires curl 7.76 or later and `jq`.

1. Copy the host and workspace ID from the browser URL of the workspace, which looks like `https://<app-host>/w/<workspace-id>/app/...`, and load credentials:

   ```bash
   REGION="us-west-2"
   PROFILE_NAME="<sso-profile>"
   APP_HOST="<app-host>"            # host only, no https://
   WORKSPACE_ID="<workspace-id>"
   REPO_DIR="<path-to-this-checkout>"

   eval "$(aws configure export-credentials \
     --profile "${PROFILE_NAME}" \
     --format env)"
   ```

2. Find the data source ID for the domain:

   ```bash
   curl --silent --show-error --fail-with-body \
     "https://${APP_HOST}/w/${WORKSPACE_ID}/api/saved_objects/_find?type=data-source" \
     --aws-sigv4 "aws:amz:${REGION}:opensearch" \
     --user "${AWS_ACCESS_KEY_ID}:${AWS_SECRET_ACCESS_KEY}" \
     --header "x-amz-security-token: ${AWS_SESSION_TOKEN}" \
     --header "osd-xsrf: true" \
     | jq --raw-output '.saved_objects[] | "\(.id)  \(.attributes.title)"'
   ```

   Pick the one named after the domain:

   ```bash
   DATA_SOURCE_ID="<data-source-id-from-above>"
   ```

3. Import:

   ```bash
   curl --silent --show-error --fail-with-body --request POST \
     "https://${APP_HOST}/w/${WORKSPACE_ID}/api/saved_objects/_import?overwrite=true&dataSourceId=${DATA_SOURCE_ID}" \
     --aws-sigv4 "aws:amz:${REGION}:opensearch" \
     --user "${AWS_ACCESS_KEY_ID}:${AWS_SECRET_ACCESS_KEY}" \
     --header "x-amz-security-token: ${AWS_SESSION_TOKEN}" \
     --header "osd-xsrf: true" \
     --form "file=@${REPO_DIR}/config/opensearch-ui/export.ndjson" \
     | jq '{success, successCount, errors}'
   ```

   Expect `"success": true`. The IDs stay the same, so a later import with `overwrite=true` updates the objects in place.

| Symptom | Check |
|---|---|
| `curl: (6) Could not resolve host: https` | `APP_HOST` includes `https://`; set the host only. |
| `401 Unauthorized` | The request is unsigned or signed for the wrong region. Check that `REGION` matches the region in the app host. |
| `403` | Credentials expired (re-run step 1), or the role is not a workspace collaborator with write access. |
| `400` mentioning xsrf | The `osd-xsrf: true` header is missing. |
| `errors` lists `missing_references` | The data source ID is wrong; re-run step 2. |

## How the filter works

The filter is a custom query with one clause per node. A clause matches the node (`organization.name`) and any one of the node's `url.path` prefixes:

```
organization.name = <node>  AND  url.path starts with <prefix 1> OR <prefix 2> ...
```

Prefixes are case-sensitive and match from the start of `url.path`. A request counts as an archive download when its `url.path` starts with one of its node's prefixes.

## Paths in the filter

Prefixes come from the PDS node archive base paths (a crawl of the node websites on 2026-10-30). The base URLs show where each prefix is served.

| `organization.name` | `url.path` prefixes | Base URLs (standard, layout) |
|---|---|---|
| `atm` | `/PDS/data/`, `/PDS/data/PDS4/`, `/data/store/atm/` | `https://pds-atmospheres.nmsu.edu/PDS/data/` (PDS3, by volume or dataset); `.../PDS/data/PDS4/` (PDS4, by mission) |
| `en` | `/data/store`, `/data/pds4/` | `https://pds.nasa.gov/data/pds4/` (PDS4, by bundle). `/data/store` is not in the base-path list; it matches `/data/store/en/` and any `/data/store/` folder that is not a node. |
| `geo` | `/earth/`, `/mro/`, `/m2020/`, `/msl/`, `/messenger/`, `/mgn/`, `/premgn/`, `/grail/`, `/lro/`, `/lunar/`, `/insight/`, `/mer/`, `/mex/`, `/ody/`, `/mgs/`, `/radiosciencedocs/`, `/data/store/geo/` | `https://pds-geosciences.wustl.edu/<mission>/` (PDS3 and PDS4, by mission) for each prefix |
| `img` | `/img/data/`, `/data/`, `/data/store/img/` | `https://planetarydata.jpl.nasa.gov/img/data/` (PDS3 and PDS4, by mission or volume); `https://pds-imaging.jpl.nasa.gov/data/` (PDS3 and PDS4, by mission) |
| `naif` | `/pub/naif/pds/`, `/pub/naif/pds/data/`, `/pub/naif/pds/pds4/`, `/data/store/naif/` | `https://naif.jpl.nasa.gov/pub/naif/pds/data/` (PDS3, by dataset ID); `.../pds/pds4/` (PDS4, by mission). The first prefix also covers the other folders under `pds/` (`MPF/`, `doc/`, `misc/`, `wgc/`). |
| `ppi` | `/data/`, `/data/store/ppi/` | `https://pds-ppi.igpp.ucla.edu/data/` (PDS3 and PDS4, one flat directory of bundle and dataset IDs) |
| `rings` | `/pds4/bundles/`, `/pds4/archives-bundles/`, `/holdings/volumes/`, `/data/store/rings/` | `https://pds-rings.seti.org/pds4/bundles/` (PDS4, by bundle); `.../pds4/archives-bundles/` (PDS4 tar.gz archives); `.../holdings/volumes/` (PDS3, by volume set) |
| `sbn` | `/pds4/`, `/pds3/`, `/holdings/`, `/data/store/sbn/` | `https://sbnarchive.psi.edu/pds4/` (PDS4) and `.../pds3/` (PDS3); `https://pds-smallbodies.astro.umd.edu/holdings/` (PDS3 and PDS4, flat, by bundle) |

EN's CloudFront distribution also serves each node's archive downloads under `https://pds.mcp.nasa.gov/data/store/<node>/`. The pipeline sets `organization.name` to that node for those requests ([Data processing](../../README.md#data-processing)), so every node has a `/data/store/<node>/` prefix.

Some prefixes are not confirmed against live data. The crawl could not reach every host, and a few paths (SBN `/pds3/`, IMG `/data/`) are from prior knowledge or are likely aliases. Confirm each prefix against `url.path` values in OpenSearch before relying on it.

### Not in the filter

| Source | Why |
|---|---|
| IMG, USGS (`pdsimage2` host) | Downloads are served by CloudFront distributions whose logs are not yet loaded into OpenSearch. See [Adding the USGS Imaging archive](#adding-the-usgs-imaging-archive). |
| EN PDS3 (`/data/pds3/`) | Not included. |
| HiRISE, LROC, LOLA | Data nodes with no logs available. |

## Adding the USGS Imaging archive

The USGS Imaging archive (`https://pdsimage2.wr.usgs.gov/`) is a JavaScript application on top of one CloudFront distribution per mission. The browser downloads files directly from the distribution's own hostname, so:

- A file's `url.path` is its path inside the distribution, for example `/NIMS/go_1006/aareadme.txt` for Galileo. It does not include the mission name used on the site (`/Galileo/`), so mission path prefixes do not match.
- Each distribution has its own hostname, which CloudFront logs as the host header and the pipeline stores in `url.domain`.

So the filter should match the distribution hostnames in `url.domain`, not path prefixes. Once the distributions' CloudFront logs are loaded, add one clause to the filter: the `organization.name` the logs are loaded under, and `url.domain` equal to any of the distribution hostnames. Hostnames avoid listing hundreds of volume folders that change as volumes are added.

Get the current list of distributions from the site's own script, which maps each mission path to a distribution:

```bash
WORKDIR="$(mktemp -d)"
SITE="https://pdsimage2.wr.usgs.gov"
curl -sS -o "${WORKDIR}/main.js" "${SITE}/index-style/js/main.js"
grep -o -E 'Path:"[^"]+",URL:"https://[a-z0-9]+\.cloudfront\.net"' "${WORKDIR}/main.js"
```

To see what a distribution holds, list its top-level folders. Each distribution answers a standard S3 listing request:

```bash
DISTRIBUTION_URL="<distribution URL from the list above>"
curl -sS "${DISTRIBUTION_URL}/?delimiter=/"
```

The `Prefix` values under `CommonPrefixes` in the XML are the top-level folders. A few distributions refuse the listing with HTTP 403; their hostnames still work for the `url.domain` match. Repeat the first command before adding the clause, because the site's list of distributions can change.

## CloudFront egress dashboard

**[Batch] CloudFront Egress** answers who is downloading data through CloudFront, what they download, and how much. It needs no new tag or reprocessing: the dashboard query is `event.dataset:*.cloudfront.*`, and the pipeline already sets that dataset on every CloudFront event (`en.cloudfront.main`, `en.cloudfront.legacy`).

IMG appears because EN's distribution serves `/data/store/img/`. The pipeline sets `organization.name` to `img` for those requests, so the dataset is `en.cloudfront.*` and the node is `img`. Use `organization.name` to split nodes; use `event.dataset` to select CloudFront.

Volume is the sum of `http.response.body.bytes` for status 200 and 206. Each panel carries that status filter itself; the dashboard query only selects CloudFront.

| Question | Panels |
|---|---|
| How much, and from which node | Egress, request and unique-IP metrics; volume over time by node; by node; by host header; top 5 domains over time; cache result by node |
| Who | Map; top domains; top countries; top source IPs with domain; top users with their top agents; bot vs. human by volume; top clients by tool (`user_agent.name`) |
| What and why | Top folders 3 and 4 levels deep (`url.path_depth`); top objects; top referrers; cache result by volume |

The folder tables use the `include` regular expression in each table's JSON input to keep one depth from `url.path_depth`, which holds every prefix of the path. Edit that expression in the visualization to change the depth.

A new CloudFront source (for example a separate IMG distribution) is picked up once its input sets an `event.dataset` containing `.cloudfront.`.

## CloudFront traffic quality dashboard

**[Batch] CloudFront Traffic Quality** (query `event.dataset:*.cloudfront.*`) finds bots, spoofed user agents, and blocked or edge-generated traffic. Every panel is a heuristic that produces candidates to check, not a verdict.

| Signal | Panel | How it works |
|---|---|---|
| Declared AI crawlers | Declared AI Crawlers | Matches crawler names in `user_agent.original.text` (case-insensitive). A crawler that hides its name is not counted. Update the name list in the visualization as crawlers change. |
| Rotating user agents | IPs Rotating User Agents | Source IPs ranked by distinct `user_agent.original` values. |
| Browser agent, bot behavior | Browser Agents with No Referrer | Browser agents (`user_agent.name`) with no referrer, ranked by distinct paths. |
| Browser agent from a cloud host | Browser Agents from Cloud Hosts | Browser agents whose `source.registered_domain` is a cloud or hosting provider. Extend the domain list in the visualization. |
| Spoofed search bot | Search Bot Agents Failing Reverse DNS | Googlebot or bingbot agents whose reverse DNS is not Google or Microsoft. A source with no reverse DNS record shows its IP as `source.domain`, so verify before blocking. |
| Connection and network | HTTP Version by Agent Type, Browser Agents on HTTP/1.1, Top ASNs, Browser Agents by ASN, TLS Version and Cipher, Range Requests by Tool and over time | Uses `http.version`, `source.as.number`, `tls.*` and `aws.cloudfront.range_start`. A panel shows only events that carry its field; the ASN is in the CloudFront JSON logs only. Real browsers use HTTP/2 or 3, so a browser agent on HTTP/1.1, or one from a hosting provider's ASN, is a scraper candidate. |
| Blocked and edge-generated traffic | Result Type over time, Detailed Result Types, 403 Responses by Source, 403 Top Paths | `aws.cloudfront.*result_type` values and 403 responses. AWS WAF denials appear in the CloudFront log only as 403 responses. Per-rule WAF block counts are in the WAF logs, which this pipeline does not load. |

The dashboard also reuses the Bot vs. Human, Bot Share by node, Top Error Sources, and Suspicious Query Sources panels.

## Changing the filter

Edit it in Dashboards, not in the file: the export stores the filter twice (as a query and as a string of the same query), and both must match.

1. Open the dashboard, edit the **Archive paths (all nodes)** filter, and use the **Custom DSL** option.
2. Add or remove `prefix` entries under the node's `url.path` clause, or add a clause for a node, and save the filter and the dashboard.
3. Export the dashboard with its related objects under **Dashboards Management > Saved objects**, and replace `export.ndjson` with the result.
