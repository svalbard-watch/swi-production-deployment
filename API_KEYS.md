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

Not a third-party key: `SWI_REDIS_PWD` is just this stack's own `redis` password - any
strong string works, nothing to request.
