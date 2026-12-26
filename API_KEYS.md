# API keys

Third-party API keys are needed, used by `CRON_metobs_cache`. Other cron
job (`CRON_seaice_cache`, `CRON_avalanche_cache`, `CRON_AAforecast_cache`) hits keyless
public endpoints and needs nothing here.

| Env var | Where to get it |
|---|---|
| `SWI_METOBS_HOLFUY_API_KEY` | Ask UNIS / the dev team - not a public signup, it's tied to an existing Holfuy account. |
| `SWI_METOBS_FROST_API_KEY` | Free, self-service - register at <https://frost.met.no/auth/requestCredentials.html>. The client ID you get back *is* the key. |

Both, like `SWI_ESRI_API_KEY` and `SWI_ESRI_TOKEN_SECRET` below, are required in `stack.yml` — if either is missing from `.env`, `docker stack deploy`
refuses to deploy the stack outright rather than failing silently.

## Register of secrets

Every secret the stack uses: names only, **never a value**, also not in an issue or a pull request. The
values are in Dokploy's environment, one per environment (production, pre-prod).

| Secret | Used by | What it gives access to | Owner | Expires | Last changed |
|---|---|---|---|---|---|
| `SWI_REDIS_MAPPROXY_PWD` | `redis`, `mapproxy-server` | The map tiles in this stack's Redis | _fill in_ | never | _fill in_ |
| `SWI_REDIS_METOBS_PWD` | `redis`, `met-public-api` | The API's cache in this stack's Redis | _fill in_ | never | _fill in_ |
| `SWI_METOBS_HOLFUY_API_KEY` | `CRON_metobs_cache` | Holfuy station data | _fill in_ | _fill in_ | _fill in_ |
| `SWI_METOBS_FROST_API_KEY` | `CRON_metobs_cache` | MET Norway's Frost API | _fill in_ | _fill in_ | _fill in_ |
| `SWI_ESRI_API_KEY` | `esri-cache` | World Imagery tiles (details below) | _fill in_ | at most 1 year, see the table below | _fill in_ |
| `SWI_ESRI_TOKEN_SECRET` | `frontend` | Signs the app's tile tokens | _fill in_ | never | _fill in_ |
| `SWI_GITHUB_TOKEN` (optional) | `met-public-api` | GitHub's public content, with a higher request limit | _fill in_ | _fill in_ | _fill in_ |
| `SWI_BASICAUTH_USERS` (staging) | Traefik | The password in front of a staging site, as a hash | _fill in_ | never | _fill in_ |
| `SWI_SEAICE_MONITORING_ENDPOINT`, `SWI_AVALANCHE_MONITORING_ENDPOINT`, `SWI_METOBS_MONITORING_ENDPOINT`, `SWI_AAFORECAST_MONITORING_ENDPOINT` | The four `CRON_*` jobs | The address may contain the monitoring service's key: whoever has it can report a run | _fill in_ | _fill in_ | _fill in_ |
| `SWI_APP_PRIVATE_KEY` (GitHub Actions, not in the stack) | The workflows of this repository | The project's GitHub App | _fill in_ | never | _fill in_ |

Rules:

- **Change a secret when someone who could read it leaves**, when it may have been seen (a log, a
  screenshot, a chat), and before it expires. Then update its line here.
- **Order:** make the new one, put it in Dokploy, redeploy, check, then revoke the old one. Services
  read the `SWI_REDIS_*_PWD` passwords when they start, so `redis` and the service that uses one change together.
- **A different value in each environment**, so that a leak in pre-prod does not open production.
- **`SWI_GITHUB_TOKEN`:** a fine-grained token with read access to public repositories only, no other
  permission, and an expiry date. The backend works without it, with fewer requests an hour.
- **A new secret** gets its line here in the pull request that adds it to `stack.yml`
  (`tests/test_secret_register.py` checks this).

## Esri World Imagery (`SWI_ESRI_API_KEY`)

The World Imagery base layer comes from an ArcGIS Location Platform account, under Esri's
Location Platform Agreement (E204).
Only the `esri-cache` service holds the key: it adds it to its requests to Esri, so it never
reaches a browser and is kept out of its logs.

- **Account.** A personal Location Platform account, dedicated to Svalbard Watch.
  Only its owner can create or rotate keys and read the usage; ask them. Pay-as-you-go is off, so
  Esri stops serving at the free tier's 2 million tiles a month, and the layer shows
  "Imagery not available" until the 1st.
- **Key.** One API key credential per environment (production, preprod), with only the
  *Basemaps* privilege. Local development and staging run without one.
- **Expiry.** A key lasts at most one year. Write the expiry date of each key in the table below
  when you create it.
- **Rotation.** A credential has two key slots. Generate the second one, put it in Dokploy,
  redeploy, check that tiles load, then revoke the first.
- **No referrer restriction.** Tested in December 2026: the imagery service ignores it, so it
  protects nothing for a key used by a server, and a later change on Esri's side could start
  refusing our requests. Leave the key's referrer list empty.
- **Usage.** In the Location Platform dashboard. The `esri-cache` logs show each request with
  `cache=HIT` or `cache=MISS`; only a MISS counts against the free tier.

| Environment | Expires |
|---|---|
| production | _not created yet_ |
| preprod | _fill in_ |

`SWI_ESRI_TOKEN_SECRET` is not a third-party key: any random string (for example
`openssl rand -base64 32`), different per environment. The frontend signs the short-lived tile
tokens it gives its own pages with it. Changing it only makes open pages fetch a new token.

Not a third-party key: `SWI_REDIS_MAPPROXY_PWD` and `SWI_REDIS_METOBS_PWD` are the passwords of this stack's own Redis users - any
strong string works, nothing to request.
