# swi-production-deployment

Deploys the SWI production stack to [Dokploy](https://dokploy.com) as a single Docker Swarm
stack (`stack.yml`, single node, chosen for Dokploy's zero-downtime rolling-update
support). It is a stack file for `docker stack deploy`, not a Docker Compose file: Compose-only
keys such as `restart`, `depends_on`, `pre_start` or container-level `labels` do not belong in it
(`python scripts/lint_stack.py stack.yml` checks this, and CI runs it).

## Run it locally

Everything below runs the real stack on your own machine, behind the same Traefik routing
and TLS setup Dokploy uses in production - the fastest way to see whether a change actually
works before it goes anywhere near a promotion PR.

**Prerequisites**: Docker Desktop (or another Docker Engine) with a single-node Swarm, Docker
Compose v2 (only used for the local Traefik), and `openssl` (for the local TLS cert - already
on macOS/Linux; on Windows, Git Bash ships it). A stack needs Swarm mode, so run
`docker swarm init` once; undo it with `docker swarm leave --force`.

```bash
# 1. Create the external network Dokploy provides in production (an attachable overlay
#    network, so the Swarm services and the Traefik container can share it)
docker swarm init   # skip if this Docker is already a Swarm manager
docker network create --driver overlay --attachable dokploy-network

# 2. Generate a local TLS cert and start Traefik (full detail: traefik-testing/readme.md)
cd traefik-testing
mkdir -p certs
openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
  -keyout certs/local.key -out certs/local.crt -subj "/CN=*.localhost"
docker compose -f compose.yml up -d
cd ..

# 3. Configure your local .env
cp .env.example .env
```

Now edit `.env`: everything already defaults to `*.localhost` hosts, fine as-is for local
testing, but set **`SWI_MAPPROXY_REPLICAS=1`, `SWI_TITILER_REPLICAS=1` and
`SWI_METOBS_REPLICAS=1`** - the example file defaults to `3` (production's value) since
it's meant to double as a template for real deployment, and running 9 containers for 3
services on a laptop is unnecessary weight for a dev loop.

```bash
# 4. Deploy the stack. `docker stack deploy` does not read .env itself (Dokploy injects
#    the variables in production), so export it into the shell first. The cron services
#    need real upstream API keys to fetch data (see API_KEYS.md); with placeholder keys
#    they just fail their first run, or scale them to 0 as below.
set -a; . ./.env; set +a
docker stack deploy -c stack.yml swi
docker service scale swi_CRON_metobs_cache=0 swi_CRON_AAforecast_cache=0 \n  swi_CRON_avalanche_cache=0 swi_CRON_seaice_cache=0

# Give services a minute to pass their start_period healthchecks
docker stack services swi
docker stack ps swi
```

**Try it**:
Everything is on one host, split by path:

- App: `https://portal.localhost/`
- MapProxy: `https://portal.localhost/mapserver/wmts/1.0.0/WMTSCapabilities.xml`
- Met observations API: `https://portal.localhost/api/health` and `/api/docs`; the data is
  under `/api/v3/`
- Titiller (tiles): `https://portal.localhost/tiles/health`
- Elevation API: `https://portal.localhost/oeapi/v1/svalbard?locations=78.22,15.62`
  (Open Topo Data; the Open-Elevation `.../oeapi/v1/lookup` path still works during the
  migration). The first start downloads and prepares the terrain model (before the server starts), about
  a minute for the 50 m model and a few minutes for the 20 m one
- Traefik dashboard: `https://dashboard.localhost` (password `test123`, a local-only
  convenience credential, not a real secret)

All through the self-signed local cert - pass `-k`/`--insecure` with `curl`, or click
through the browser warning.

**A CORS asymmetry to know about going in**: mapproxy, titiller, and elevation_api enforce
CORS at the Traefik layer (a `*cors` middleware label on each router in `stack.yml`);
`met-public-api` instead enforces it at the application level (FastAPI's own CORS
middleware, driven by the same `CORS_ALLOWED_ORIGINS` env var). Both end up producing the
same `Access-Control-Allow-Origin` header from the client's point of view, just added by a
different layer - this is intentional (stacking both on `met-public-api` would produce
duplicate/conflicting headers), not something to "fix" if you notice it while poking around
Traefik's config. See the comment at the top of `stack.yml` and
`traefik-testing/readme.md` (which also covers verifying it directly with `curl`) for more.

**Tear down**:
```bash
docker stack rm swi
docker compose -f traefik-testing/compose.yml down -v
docker network rm dokploy-network
docker swarm leave --force   # only if you ran `docker swarm init` just for this
```

## What's in the stack

`stack.yml` is one file, organized into commented sections:

| Section | Services | Source repo |
|---|---|---|
| map-service | `mapproxy-server`, `CRON_seaice_cache`, `CRON_avalanche_cache` | `swi-mapproxy`, `swi-mapcache-seaice`, `swi-avalanche-caching` |
| met-service | `met-public-api`, `met-tilling-api`, `CRON_metobs_cache`, `CRON_AAforecast_cache` | `swi-metobs-backend`, `swi-titiller`, `swi-metobs-caching`, `swi-aromearctic-caching` |
| elevation-service | `elevation_api` | `swi-elevationapi` |
| frontend | `frontend`, `landing-proxy` | `swi-frontend`, `swi-landing` (GitHub Pages) |

Plus a shared `redis` used by both mapproxy (tile cache) and met-public-api (response
cache). Usage statistics go to Umami, a separate Dokploy app (`umani-production-deployment`):
the frontend's proxy posts the events to Umami's internal address on `dokploy-network`
(`NUXT_UMAMI_HOST=http://swi-umami:3000`), never through Umami's public URL. Umami's public
router drops the visitor-address header, so switch `NUXT_UMAMI_HOST` before deploying that
change, or new visits lose their country. Routing and CORS are handled by Traefik via Swarm service labels (`deploy.labels`;
Dokploy runs Traefik on the `dokploy-network` external network) - see the CORS note above for the one exception.

`mapproxy-server`, `met-public-api`, and `met-tilling-api` read their replica count from
`SWI_MAPPROXY_REPLICAS`, `SWI_METOBS_REPLICAS` and `SWI_TITILER_REPLICAS` respectively
(each defaults to `3`, production's value - leave them unset in the production Dokploy
project). `frontend` defaults to 1 (`SWI_FRONTEND_REPLICAS`). `elevation_api` always runs
1 - it's already minimal in both environments, nothing to override. These replace the
former single `SWI_SERVICE_REPLICAS`, which is no longer read.

### Networks

Each service is only on the networks it needs, so one that is taken over cannot reach the others.
`tests/test_stack_networks.py` holds the full list.

| Network | Services | Why |
|---|---|---|
| `dokploy-network` | the services with a public route, and Traefik | Public traffic. Shared with everything else on the server |
| `internal` | `frontend`, `mapproxy-server`, `met-public-api`, `titiler-cache`, `elevation_api` | The frontend server's own requests, by the `int-*` names |
| `redis` | `redis`, `mapproxy-server`, `met-public-api` | The cache. No way out to the internet |
| `titiler` | `met-tilling-api`, `titiler-cache` | Tiles only leave through the cache. No way out to the internet |
| `esri` | `esri-cache`, `frontend` | The Esri key stays behind the frontend's checks |
| `jobs` | the `CRON_*` jobs | They only fetch from the internet, and pass their data on through volumes |

Redis has one user per service (`mapproxy`, `metobs`), each with its own password, key prefixes and
commands; the `default` user is off. The rules are in the `redis` service of `stack.yml`. When a new
image starts to use another command or prefix, Redis refuses it and the service works without that
cache entry. There is no admin user on purpose. To look inside Redis (`ACL LOG` lists what was
refused), add a line such as `user admin on >a-temporary-password ~* +@all` to the ACL block,
deploy, and take it out again afterwards.

On the server, `docker network inspect dokploy-network` lists what else is attached to the shared
network. No database belongs there.

### Stack name (Dokploy app name) limit

Swarm names every service `<stack name>_<service name>` and rejects names over 63 characters
(`failed to create service ...: name must be 63 characters or fewer`). Dokploy builds the stack name
as `<project>-<app name>-<random suffix>`, so long project and app names overflow it. The longest
service here is `CRON_AAforecast_cache` (21 characters), so the whole stack name may be
**at most 41 characters** (`python scripts/lint_stack.py stack.yml` prints the limit). Short names such
as project `swi-preprod` and app `stack` give `swi-preprod-stack-<suffix>` (about 24). The stack name
also prefixes the volume and network names, so pick it once: renaming later creates new, empty volumes.

### Cron jobs

The four `CRON_*` services (`swi-metobs-caching`, `swi-aromearctic-caching`, `swi-avalanche-caching`,
`swi-mapcache-seaice`) are built on [swi-cron-base](https://github.com/svalbard-watch/swi-cron-base).
Each container runs its job once at start and stays alive; a Dokploy Schedule re-runs it with
`run-cron` (`/swi/run-cron.sh`). The schedules live in the Dokploy UI, not in this repo.

`run-cron` runs one job at a time. A start while a run is still active is skipped. A run longer than
`SWI_CRON_MAX_SECONDS` makes the container **unhealthy**, and Swarm replaces it, which ends the stuck job
(the replacement runs the job once on start). `0`, or unset, is strict: any overlapping start makes the
container unhealthy.

| Service | Schedule (Dokploy) | `SWI_CRON_MAX_SECONDS` default | Variable |
|---|---|---|---|
| `CRON_metobs_cache` | every 10 minutes | 600 | `SWI_CRON_METOBS_MAX_SECONDS` |
| `CRON_AAforecast_cache` | 01:30, 07:30, 13:30, 19:30 UTC | 1200 | `SWI_CRON_AAFORECAST_MAX_SECONDS` |
| `CRON_avalanche_cache` | daily | 300 | `SWI_CRON_AVALANCHE_MAX_SECONDS` |
| `CRON_seaice_cache` | polled | 180 | `SWI_CRON_SEAICE_MAX_SECONDS` |

Each job also calls a heartbeat URL after a successful run, so a monitoring service raises an alert
when the runs stop, even if a failed run leaves the old data online: `SWI_METOBS_MONITORING_ENDPOINT`,
`SWI_AAFORECAST_MONITORING_ENDPOINT`, `SWI_AVALANCHE_MONITORING_ENDPOINT` and
`SWI_SEAICE_MONITORING_ENDPOINT`. Unset, the job runs without one.

Create one monitor per job and per environment, and put its URL in the Dokploy variables. In Cronitor (now
Monitor.io) or OneUptime, make it a cron job monitor with the schedule set in Dokploy (UTC). In another
service, use a check that expects a call at that interval. Settings that alert on the first bad run:

| Monitor | Schedule | Grace time | What the job reports |
|---|---|---|---|
| observations (`CRON_metobs_cache`) | every 10 minutes | 20 minutes | success, when a run reached at least one station (from the release with svalbard-watch/swi-metobs-caching#63) |
| AROME forecast (`CRON_AAforecast_cache`) | 01:30, 07:30, 13:30, 19:30 UTC | 1 hour | success, when a run wrote every product |
| avalanche (`CRON_avalanche_cache`) | daily | 1 hour | start, then success or failure |
| sea ice (`CRON_seaice_cache`) | as in Dokploy | 1 hour | start, then success or failure; an older chart than the latest one due is a failure |

- **Avalanche and sea ice** report starts and failures only to Cronitor and OneUptime, from the releases
  with svalbard-watch/swi-avalanche-caching#62 and svalbard-watch/swi-mapcache-seaice#42. Before those, do
  not set the avalanche URL: a monitoring service that is down stops the job. Any other service gets
  successes only, so the missing call raises the alert.
- **OneUptime:** the Cron Job monitor needs a version with OneUptime/oneuptime#12127. Without it, use an
  Incoming Request monitor, which gets the successes.
- **Sea ice:** charts come out on weekdays at 15:00 UTC. Schedule a run after the chart is normally out. A
  weekday without a chart, such as a public holiday, raises an alert although the job works.
- **Alerts** go to at least two people. Test each monitor once: pause its schedule in Dokploy, wait for
  the alert, then start the schedule again.

To see a stuck job: `docker service ps <stack>_CRON_metobs_cache` shows the replaced tasks, and
`docker inspect` on the container shows the healthcheck message (for example "run active for 640s, longer
than SWI_CRON_MAX_SECONDS=600").

### Staging vs production

Both environments deploy this same `stack.yml`; the Dokploy environment variables make
the difference.

| | Production | Staging |
|---|---|---|
| Name (required) | `SWI_ENV_NAME=prod` | `SWI_ENV_NAME=preprod` |
| Replicas | defaults (3 / 3 / 3) | `SWI_MAPPROXY_REPLICAS=1`, `SWI_TITILER_REPLICAS=1` (metobs stays 3) |
| Password | none (`SWI_AUTH_MIDDLEWARE` unset, no-op `swi-open`) | `SWI_AUTH_MIDDLEWARE=swi-gate` + `SWI_BASICAUTH_USERS` (HTTP basic auth on every public router) |

Both serve everything on `SWI_FRONTEND_HOST`, split by path (see the top of `stack.yml`), so
one DNS record per environment is enough and one basic-auth login covers the whole app.

**On one server.** Production and staging share the server, its Traefik and `dokploy-network`:

- `SWI_ENV_NAME` starts the name of every Traefik router, service and middleware
  (`prod-frontend`, `preprod-frontend`). Traefik drops a router that two stacks define under one
  name, so the two values must differ. Changing it on a running stack interrupts the routes for
  a moment, until every service has its new labels.
- On `dokploy-network`, a service name such as `met-public-api` can answer from either stack.
  The frontend uses the `int-*` aliases instead, which exist only on its own `internal` network.

### Before the launch: the countdown page

`SWI_ACCESS_RULE` is a Traefik rule that decides who reaches the app. While it is set, only the
matching addresses do. Everyone else gets the countdown page of
[swi-landing](https://github.com/svalbard-watch/swi-landing), and every other path, APIs and
tiles included, redirects to it:

```sh
SWI_ACCESS_RULE='ClientIP(`203.0.113.7`) || ClientIP(`198.51.100.20`)'
```

- **Launch:** remove the variable and redeploy. Open countdown pages switch to the app by
  themselves. To close again, set it back and redeploy.
- **Addresses** are entered only in Dokploy. Home addresses change without notice: whoever is
  suddenly locked out needs their new address added.
- **`landing-proxy`** (nginx) fetches the page from GitHub Pages, sends GitHub nothing about the
  visitor, and keeps the page for 5 minutes, or longer if GitHub does not answer. A new version
  of the page shows after up to 5 minutes.
- **It fails closed:** if `landing-proxy` is down, visitors get an error, not the app.
- It needs DNS only: behind Cloudflare's proxy, `ClientIP` sees Cloudflare's address, so nobody
  reaches the app.
- With `SWI_ACCESS_RULE` unset, `landing-proxy` runs but no visitor reaches it.

### Tile caching

Traefik sends `Cache-Control: public, max-age=60` on MapProxy's answers. Sea ice
(`met_icechart`) and avalanche (`avalanche-forecast-0`, `-1`) tiles and legends are the
exception: they go through the `mapproxy-revalidate` router, which leaves MapProxy's own
headers in place. That needs a `swi-mapproxy` image that sends `Cache-Control: no-cache`
and an `ETag` for them; an older one lets browsers keep them for 72 hours.

### Public paths

Traefik only passes `GET`, `HEAD` and `OPTIONS` requests to the services, and only on these paths.
Anything else under `/mapserver/`, `/tiles/`, `/oeapi/` or `/api/v3/` gets a 404 (the `swi-refuse`
router). A service that is down also answers 404 on its paths, except `/api/v3/` (502).

| Service | Paths |
|---|---|
| MapProxy | `/mapserver/wmts/...`, `/mapserver/service` (also `ows`, `wms`), `/mapserver/metadata/<layer>/legend.html` and `.json` |
| Titiler | `/tiles/tiles/WebMercatorQuad/{z}/{x}/{y}`, `/tiles/point/{lon},{lat}`, `/tiles/health`, `/tiles/openapi.json` |
| Elevation | `/oeapi/v1/svalbard`, `/oeapi/v1/lookup` |
| Met observations | `/api/v3/...`, `/api/docs`, `/api/openapi.json`, `/api/health` |

A new endpoint outside these paths needs a change to its router's rule in `stack.yml`, and a line in
`PublicPathsTest` (`tests/test_stack_routes.py`).

In QGIS, add the WMTS as `https://<host>/mapserver/wmts/1.0.0/WMTSCapabilities.xml`. Tiles asked for
through `/mapserver/service` count towards the lower WMS limit below.

### Rate limits

Every public route is limited per visitor (an IPv4 address or an IPv6 /64), with 429 above the
limit. The defaults are sized for about 60 students working behind one address:

| Class | Routes | Requests/s | Burst | Concurrent | Variables (`..._AVG`, `..._BURST`) |
|---|---|---|---|---|---|
| tiles | `/mapserver/`, `/tiles/` | 300 | 6000 | 1000 (titiler) | `SWI_RATELIMIT_TILES`, `SWI_INFLIGHT_TILES` |
| api | `/api/v3/`, `/oeapi/` | 60 | 600 | 200 | `SWI_RATELIMIT`, `SWI_INFLIGHT_API` |
| costly | `/api/v3/point-forecast/` (forecasts, soundings, NetCDF), WMS (`/mapserver/service`) | 10 | 300 | 100 | `SWI_RATELIMIT_COSTLY`, `SWI_INFLIGHT_COSTLY` |
| app | the frontend | 200 | 6000 | - | `SWI_RATELIMIT_APP` |
| umami | `/_umami/api/send` | 10 | 120 | - | `SWI_RATELIMIT_UMAMI` |
| esri | `/esri/` (World Imagery tiles) | 20 | 400 | - | `SWI_RATELIMIT_ESRI` |

**Institution networks.** Set `SWI_INSTITUTION_RULE` in Dokploy to a Traefik rule matching
their ranges, to give them five times these limits:

```sh
SWI_INSTITUTION_RULE='ClientIP(`198.51.100.0/24`) || ClientIP(`203.0.113.0/24`)'
```

The ranges are not committed. Behind Cloudflare the rule can't match (Traefik sees Cloudflare's
address), so the normal limits apply. After a release, watch the access log for 429s and tune.

### Cloudflare and blocking

Both are off by default, and are set in Dokploy's environment (then redeploy). The full
procedure, with the Cloudflare settings to prepare in advance, is the traffic escalation
runbook (`docs/runbooks/traffic-escalation.md` in `swi-maintenance`).

**Cloudflare (temporary use only).** To switch it on: set the DNS records to *Proxied*, wait
5 minutes, then set `SWI_EDGE=cloudflare`. Every public router of this stack then refuses
(403) requests that do not come from Cloudflare, and the rate limits count the visitor
address from `Cf-Connecting-Ip`. To switch it off, in reverse: remove `SWI_EDGE`, then set
the records back to *DNS only*. HTTPS is unchanged: set Cloudflare's SSL mode to
*Full (strict)*, which accepts the Let's Encrypt certificates.

**Deny-list.** `SWI_DENY_RULE` is a
[Traefik rule](https://doc.traefik.io/traefik/reference/routing-configuration/http/routing/rules-and-priority/);
requests it matches get a 403, on every host behind this Traefik:

```sh
SWI_DENY_RULE='ClientIP(`203.0.113.0/24`) || HeaderRegexp(`User-Agent`, `(?i)badbot`)'
```

`ClientIP` sees the address that connects to Traefik, so behind Cloudflare use
``Header(`Cf-Connecting-Ip`, `203.0.113.7`)`` or block in Cloudflare.

### Titiler cache

`met-tilling-api` is no longer routed by Traefik. The `titiler-cache` service (nginx)
sits in front of it: successful `GET`/`HEAD` responses are cached for 10 minutes (stale
copies are served on errors or while refreshing, `/health` is never cached, and every
response carries `X-Cache-Status: HIT|MISS|BYPASS|STALE`). The cache is shared by the
public `/tiles/` route and the staging frontend proxy, lives in the `titiler-cache`
volume (max 2 GB), and CORS is still added by Traefik after it.

### Esri World Imagery cache

The frontend serves the World Imagery base layer at `/esri/`, and checks every tile request:
it must come from the app's own page, carry a valid short-lived token, and stay within the
world below zoom 7 or the Svalbard area above it (up to zoom 17). It then asks the internal
`esri-cache` service (nginx), which adds the API key (`SWI_ESRI_API_KEY`, see `API_KEYS.md`)
and fetches the tile from Esri. `esri-cache` has no Traefik route, sends Esri none of the
visitor's headers, and keeps the key out of its logs: its access log has one line per request
with `cache=HIT|MISS`, and its error log only shows critical errors.

Imagery tiles are kept for 1 hour (Esri allows a day) in the `esri-cache` volume (max 2 GB).
Esri's answers that are not images, such as errors and missing tiles, are never cached.
Sharing cached tiles between visitors is a decision recorded in the Esri compliance issue in
`swi-maintenance`; to stop it, remove the `proxy_cache` lines from `esri-cache` and redeploy.

Two repos feed config into running containers at boot rather than build time —
`swi-mapproxy-configuration` (mapproxy.yaml) and `swi-metobs-station-configuration`
(station lists) are `git pull`ed live by `swi-mapproxy` and `swi-metobs-caching`
respectively. A change there takes effect on the next container restart, not a new image
tag.

### TLS certificates

Every TLS router asks Traefik for its certificate through one resolver,
`tls.certresolver=${TRAEFIK_CERT_RESOLVER-letsencrypt}` (`tests/test_stack_routes.py` keeps it
that way). The resolver's *name* chooses the certificate provider and the ACME challenge; the
resolvers themselves are defined in Traefik's static configuration, which is Dokploy's Traefik
setting, not this repository.

- Unset: `letsencrypt`, Dokploy's own resolver (Let's Encrypt, HTTP-01 challenge).
- Another name: a resolver you added to Dokploy's Traefik, for example a DNS-01 challenge through
  Cloudflare's API (certificates renew whatever the DNS records point to), or another ACME
  provider (`caServer`, plus EAB credentials if the provider needs them).
- Empty (`TRAEFIK_CERT_RESOLVER=`): no resolver, for local testing with the self-signed cert.

A second resolver in Traefik's static configuration looks like this (the Cloudflare token goes
in Traefik's environment as `CF_DNS_API_TOKEN`, scoped to DNS edits of the one zone):

```yaml
certificatesResolvers:
  letsencrypt-dns:
    acme:
      email: <operations address>
      storage: <the folder of Dokploy's acme.json>/acme-dns.json
      dnsChallenge:
        provider: cloudflare
```

Then set `TRAEFIK_CERT_RESOLVER=letsencrypt-dns` in the Dokploy project and redeploy. Umami
(`umani-production-deployment`) reads the same variable.

### HSTS

The shared `swi-sechdrs` middleware sends `Strict-Transport-Security` with a six-month max-age
(`SWI_HSTS_SECONDS`, default `15552000`; `0` sends no header, as for local dev).
`includeSubDomains` (`SWI_HSTS_INCLUDE_SUBDOMAINS`) and `preload` (`SWI_HSTS_PRELOAD`) are off
by default. Turning them on binds **every** subdomain of the host to HTTPS in browsers that have
seen the header, so first check that each of them serves HTTPS (demo, preprod, Umami, and anything
else under the domain). The browsers' preload list also needs `SWI_HSTS_SECONDS` of at least
`31536000` (one year), both toggles on, and a submission at <https://hstspreload.org>. Taking a
domain off that list takes months, so treat it as permanent.

### The map server's pages

MapProxy's HTML (the layer legends that QGIS users and the job checks open, and MapProxy's own
pages) is served under `/mapserver/` on the app's host name. The `mapproxysandbox` middleware, on
the four `mapproxy-*` routers, sends `Content-Security-Policy: sandbox allow-scripts;
frame-ancestors 'self'`: such a page runs with an opaque origin, apart from the app, and only the
app may frame it. Tiles, capabilities and the JSON legends the app reads are not rendered as
pages, so the policy leaves them alone.

### Logs and how long they are kept

The privacy policy (section 3.1) promises that the logs of the reverse proxy and the services
behind it are kept at most 30 days.

| Log | Where | What it holds | Kept |
|---|---|---|---|
| Traefik access log | Dokploy's Traefik (Dokploy, *Requests*) | Visitor address, time, host, path, status | Dokploy's request-log cleanup keeps the last 1000 entries, daily at 00:00 by default: well under a day of traffic |
| Container logs, every service | Docker, `json-file` | Start-up and error messages; nginx and API request lines without anything about the visitor | At most 3 files of 10 MB per container (`x-logging` in `stack.yml`) |
| Umami | `umani-production-deployment` | No request log | See that repository |

Docker caps container logs by size, not age, so the 30 days rest on their content. Traefik
reaches every service from its own address, so no container sees a visitor's address. The
nginx access logs (`titiler-cache`, `esri-cache`, `landing-proxy`, and `swi-elevationapi`'s image) record only
time, method, path without query, status and timings. `tests/test_stack_logging.py` fails
if a service loses its cap or an nginx log gains the address, user agent, referrer or query.

The Traefik access log is the only log with visitor addresses. Its cleanup is a Dokploy
setting (*Requests*, cron schedule of the request-log cleanup), not part of this repository:
keep it at least monthly, and check it after a Dokploy update. To confirm the caps on a
running service: `docker inspect --format '{{.HostConfig.LogConfig}}' <container>`.

## Secrets

Real values for everything in `.env.example` live in Dokploy's own environment-variable
UI — nothing sensitive is committed here. See `API_KEYS.md` for exactly which env vars are
real third-party API keys, what each one is for, and how to get one.

## Legal documents

The metobs backend serves the privacy policy and terms of service (`/v3/legal/...`) and the About-panel
data (`/v3/project/...`) from its own origin: it fetches them from GitHub itself, at start-up and then
every few hours, so visitors never contact GitHub. Set `SWI_LEGAL_REPO` (`owner/repo`) in the environment
to publish the releases of your own legal repository; left unset, a neutral placeholder is served.
The backend's own README lists every variable and how it stays within GitHub's rate limits.

## Release flow: `staging/X.Y.Z` → `pre-prod` → `main`

1. **`staging/X.Y.Z`** — one branch per release cycle, cut from `main` the moment the
   previous cycle ships. New image versions land here automatically - see
   [Component version updates](#component-version-updates) below.
   `info/version.json`'s `release` field is kept continuously up to date during the cycle —
   its value is derived automatically from the highest-severity version bump seen across
   the services that actually changed (see `update-info.py`), not incremented by hand. A
   maintainer can also mark the cycle as a pre-release line by commenting `/alpha` or
   `/beta` (`/stable` to clear it) on this branch's promotion PR into `pre-prod` — see
   [PR commands](#pr-commands).
2. Merging the staging branch into **`pre-prod`** (a PR opened and kept up to date
   automatically - `ensure-preprod-pr.yml`): mints a GitHub pre-release at that version
   (`X.Y.Z-rc1`, or `X.Y.Z-alphaN-rc1` if marked alpha/beta), and Dokploy auto-deploys
   `pre-prod` to staging. The staging branch is *not* retired here - a fix can still land
   on it and get re-promoted, minting `-rc2`, `-rc3`, etc.
3. A standing PR **`pre-prod` → `main`** is kept up to date automatically. It's gated by a
   smoke-test workflow that actually brings the stack up and checks every service's
   healthcheck (plus the CORS checks from `traefik-testing/readme.md`) before the PR is
   mergeable — a broken stack can't reach production. It also blocks the merge outright if
   a staging fix is still mid-promotion, so production can't ship ahead of it. Merging it
   mints the real GitHub Release (`X.Y.Z`, or `X.Y.Z-alphaN` marked as a pre-release if the
   cycle was tagged alpha/beta; the qualifier is chosen on the staging PR, it cannot be
   changed on this one), creates a `release/X.Y.Z` branch as a pure historical
   marker (never touched again after creation), syncs `pre-prod` to match what just shipped,
   and cuts the next `staging/X.Y.Z+1` cycle - all with no manual steps beyond the two
   promotion-PR merges. After an alpha or beta, the next cycle is `staging/X.Y.Z` again and
   keeps that number whatever changes in it: `3.0.0-alpha1` is followed by `3.0.0` (or, with
   `/alpha`, by `3.0.0-alpha2`).

The bot work in these steps (opening the promotion PRs, the `[BOT] Update services version`
commits, the new staging branch, the pre-prod sync after a release) is done by the
`polar-night-shift` App, not the built-in `GITHUB_TOKEN`: PRs and pushes by the App start CI
by themselves, while those by `github-actions[bot]` wait for someone to approve the runs.
The App also writes the image gate comment and the replies to PR commands. When its token
cannot be made (fork and Dependabot PRs get no secrets), the built-in token writes them, as
`github-actions[bot]`.

**Dependabot pull requests.** They update the workflows' actions and always open against `main`,
where the smoke test refuses them as long as a staging promotion is open. Merge them into the
current cycle instead: on GitHub, **Edit** next to the title, and choose `staging/X.Y.Z` as the
base. They reach `main` with the release. Do not point Dependabot at `pre-prod`: every merge there
creates a release candidate.

See `.github/workflows/` for the workflows implementing each step, and
`traefik-testing/readme.md` for how to exercise the stack locally before relying on the
smoke test alone.

## Component version updates

`.github/workflows/update-versions.yml` runs `update_versions.py` twice a day (06:00 and 18:00
UTC), and on demand: *Actions → Update component versions → Run workflow*. Its *dry run* option
only writes the job summary.

For every image in the compose files, it reads the registry's tag list, so a GitHub
release whose image was never pushed is never picked. It takes the newest tag with the
same shape as the pinned one:

- `3.0.6` only moves to `X.Y.Z`, and `7.4-alpine` only to `X.Y-alpine`.
- `latest`, `3.1`, `-DEV` and similar tags are ignored.

Then, against the newest `staging/*` branch:

- **Our `ghcr.io/svalbard-watch/*` images**, majors included:
  - committed directly as `[BOT] Bump service images: …`, together with the regenerated
    `info/version.json`
  - pushed as the `polar-night-shift` App, so the push starts `ensure-preprod-pr.yml` (the
    promotion PR is opened, or its body rewritten) and the promotion PR's checks (smoke test,
    image scan) run again on the new commit
- **Third-party images** (`redis`, and `traefik` in `traefik-testing/`):
  - one PR each, from a `deps/<image>` branch, with the upstream release notes in its body
  - opened and pushed by the App too, so the smoke test and the image scan run on it (a push
    or PR made with `GITHUB_TOKEN` starts no workflow)
  - labelled `semver:major`, `semver:minor` or `semver:patch`, from the first numeric part
    of the tag that changed
  - never merged automatically: a person approves it by merging, and only then does the
    image enter the release cycle. A newer upstream version refreshes the same PR.

`.github/version-updater.yml` controls per-image behaviour:

- skip an image (`ignore:`)
- give it a custom tag pattern, as for `swi-mapproxy`'s `trixie-p3.13-mp6.0.1-0.0.12` scheme
- point its PR at a release-notes repo

An image pinned with `/hold` (see [PR commands](#pr-commands)) is listed in
`.github/image-holds.json` and left alone until `/unhold`.

Locally, run `python update_versions.py --dry-run`. Tests: `pytest tests/`.

### The map server's configuration

`mapproxy-server` checks out `SWI_MAPPROXY_CONFIG_REF` of
[swi-mapproxy-configuration](https://github.com/svalbard-watch/swi-mapproxy-configuration)
(`mapproxy.yaml` and the layer metadata) when it starts, and does not start if it cannot. The
value in `stack.yml` is a full commit id or a release tag, never a branch
(`tests/test_stack_mapproxy_config.py`), so a configuration change goes through staging and
pre-prod like an image bump.

The updater bumps it (`config_refs` in `.github/version-updater.yml`): when `main` of the
configuration repository is ahead of the pinned commit, it commits the new commit id to the
staging branch with the image bumps, and the commit lists the compare link. It never moves the pin
back, and it leaves it alone (with a warning in the run) if `main` was rewritten and no longer
contains it. To hold a configuration version, add `SWI_MAPPROXY_CONFIG_REF` to `ignore` in
that file.

## Image vulnerability scan

`.github/workflows/scan-deployed-images.yml` scans every image referenced by `stack.yml`
(the ones this organisation builds, and redis and nginx) with Trivy, daily and on pull
requests that change the stack. It lists the fixable HIGH and CRITICAL findings per image in
the run summary and as warnings.

- It starts in **report mode**: `ENFORCE: "false"` at the top of the workflow. Set it to
  `"true"` to make findings fail the run for every image that has no exception.
- An image that cannot be fixed yet goes in `.github/image-scan-exceptions.json` with a
  reason and an end date (`swi-elevationapi` today, until OpenTopoData replaces it). It is
  still scanned and shown, but never fails the run, and the exception stops working on its
  end date.
- `scripts/scan_images.py` builds the image list and the summary; its tests run first
  (`python -m unittest tests/test_scan_images.py`).
- `swi-frontend` is a private package: its "Manage Actions access" setting must grant this
  repository read access.

## PR commands

Maintainers (maintain or admin permission: the devops-team) write these in a comment on a
promotion PR, **one command per comment**: only the first line that starts with a command
runs, the rest of the comment is ignored. The exception is `/ignore`: a comment may hold several
`/ignore` lines, and each is applied or refused on its own. `.github/workflows/pr-commands.yml` runs them from `main`, so a
change to it only takes effect once it is on `main`.

| Command | Where | What it does |
|---|---|---|
| `/ignore <image> <CVE-id\|all> <reason> [until YYYY-MM-DD]` | any promotion PR | acknowledges image-gate findings on this PR (default 14 days, at most 90) and re-runs the gate |
| `/name <release name>` | `staging/*` → `pre-prod` | sets `release_name` in `info/version.json` |
| `/alpha`, `/beta` | `staging/*` → `pre-prod` | marks the cycle as a pre-release: sets `prerelease_type` in `info/version.json` to `alphaN` or `betaN`, N being the next number not yet used by a release of this version. The tags become `X.Y.Z-alphaN-rc1` at pre-prod and `X.Y.Z-alphaN` (a GitHub pre-release) in production |
| `/stable` | `staging/*` → `pre-prod` | clears it: the cycle ships as a plain `X.Y.Z` |
| `/add-ref` + a BibTeX block | `staging/*` → `pre-prod` | adds the reference to `info/references.json` |
| `/hold <image> <tag> <reason>` | `staging/*` → `pre-prod`, `pre-prod` → `main` | pins the image at that tag in `stack.yml` and records the hold: the updater skips it |
| `/unhold <image>` | the same | removes the hold; the next updater run moves the image forward |

`<image>` is the short name the gate shows (`redis`, `swi-titiller`), checked against the PR
head's `stack.yml`. The commands that change files push as the `polar-night-shift` App, so the
PR checks run again. On `pre-prod` the App must be in the Pre-prod ruleset's bypass list.

## Rollback of production

Takes production back without waiting for a staging cycle. Three scopes:

| Scope | `service` | `version` | `also` |
|---|---|---|---|
| one service | the service | its tag | empty |
| several services | the first one | its tag | the others: `redis, frontend=2.12.0` |
| full deployment | `full deployment` | a release, `X.Y.Z` | empty |

- **Services** go back to an older image tag; nothing else changes. Another service that uses
  the same image keeps its tag. Without a tag, a service takes the newest older tag it ran in
  a past `release/*`. Several services are all or nothing: one refused service refuses them all.
- **The full deployment** restores the whole `stack.yml` of a past release, image tags and
  settings together. Without a release, it takes the newest older one that differs from
  production and that production was not already rolled back from. It does **not** roll back
  the environment variables in Dokploy or the data in the volumes: the PR lists the variables
  the older stack needs and the current one does not use.

It needs the 3.0.0 layout (`stack.yml`) on `main` **and** in the release to go back to. The
2.0.9 `compose.yml` cannot be restored this way: point Dokploy at `release/2.0.9` by hand.

1. **Actions → Roll back production** (`rollback-component.yml`): fill in the scope and the
   reason. `dry_run` is on by default: it checks the tags (they must exist in the registry)
   and shows the change in the job summary. Run it again with `dry_run` off to push the
   `rollback/*` branch and open the PR to `main` (label `rollback`), as `polar-night-shift`.
   Only one rollback PR can be open at a time, because each takes the next release number.
2. **The PR is a fast lane.** The smoke test, `run-script` and the Image security gate run as
   usual. An older image may carry known CVEs: use `/ignore` if the rollback is still the
   safer choice. It does not wait for an open `staging/*` PR. **One approval from a
   maintainer** is enough: `rollback-merge.yml` merges it as the App once the required checks
   are green. This needs the App in the Main ruleset's bypass list (`pull_request` mode).
3. **The merge releases `X.Y.(Z+1)`** (`release-flow.yml`). The notes come from
   `info/rollbacks.json`, which records every rollback (release, date, reason, actor, the
   services with their tags, and the releases of a full rollback). Then:
   - `pre-prod` is fast-forwarded to `main` if it holds nothing newer. Otherwise it keeps its
     content and `main` becomes an ancestor (`git merge -s ours`).
   - The open `staging/*` branch is renamed to `staging/X.Y.(Z+2)` (its PRs follow), its
     baseline starts at the rollback release, and it gets `info/rollbacks.json`.
4. **The rolled-back version stays in staging.** While production runs below it, every
   promotion PR that brings it (or a newer tag) back shows a **⚠ Rolled back in production**
   section. Keep it back with `/hold <image> <tag> <reason>` on the staging PR, or ship it
   once the problem is fixed. After a full rollback the section stays until the next normal
   promotion, because settings may be the cause as well as tags.

The logic lives in `scripts/rollback.py` (`prepare`, `notes`, `realign`, `merge-check`),
with tests in `tests/test_rollback.py`.

## Per-service repos

The image-producing services use [release-please](https://github.com/googleapis/release-please)
for their own releases: commits accumulate into a standing release PR, and merging it cuts
the tag and builds the image in the same workflow run. `swi-mapproxy` is the exception
because its tag scheme isn't semver (`trixie-p3.13-mp7.0.0-0.0.13`): every merge that changes
the image releases it, see that repo's README. Dependabot, not Renovate, keeps each repo's
dependencies and Actions up to date, independent of the deployment-repo automation above.

Made with puffins and polar bears helped by Claude :-)
