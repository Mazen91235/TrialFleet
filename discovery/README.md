# TrialFleet address discovery

This Cloudflare Worker publishes and looks up signed Coordinator addresses. D1 retains the most recent address for each Coordinator identity. The records expire after five minutes and the Coordinator refreshes its address every minute. Credentials and evidence stay on the Worker-to-Coordinator path.

Deploy on the Workers Free plan with a Cloudflare account and Wrangler.

```sh
npx wrangler@4 login
npx wrangler@4 d1 create trialfleet-discovery
cp discovery/wrangler.example.toml discovery/wrangler.toml
```

Set `database_id` in `discovery/wrangler.toml` to the ID returned by D1.

```sh
npx wrangler@4 d1 migrations apply DISCOVERY --remote --config discovery/wrangler.toml
npx wrangler@4 deploy --config discovery/wrangler.toml
```

Set `TRIALFLEET_DISCOVERY_URL` to the deployed HTTPS origin when starting the Coordinator, or save that origin in `rendezvous-url.txt` under the Coordinator's app data. For a distribution, put the origin in the repository-root `rendezvous-url.txt` before packaging.

Open the campaign in **Internet** mode and give each Worker a join code. Reopen the same campaign database to keep the same discovery identity. Back up the corresponding `<results-db>.discovery.key` and keep it private.
