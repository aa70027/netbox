# Site synchronization

Enable the experimental synchronization service by setting `SITE_SYNC_MODE` to `master` in the central installation and `slave` at a participating data center. Use separate PostgreSQL databases. Run the Django migrations on each installation before enabling its background workers.

## Master

Set `SITE_SYNC_IDENTITY` to a UUID for the central installation. From the superuser menu, open **Site synchronization** and register each Slave with its own UUID and a unique shared token. The token is encrypted at rest using the installation's `SECRET_KEY`; the form does not redisplay it. The two-way setting permits a Slave to retrieve Master edits to supported records originally owned by that Slave. The cross-site edit setting controls writes to foreign identities if a Slave already has them.

For browser relay, set `SITE_SYNC_RELAY_ORIGINS` to the HTTPS origins of the permitted Slave installations. Include only the scheme, host and optional port. Use normal HTTPS certificate verification.

## Slave

Open **Slave synchronization settings** in the superuser menu. Set the Slave identifier, the Master identifier, the shared token, and one or more HTTPS URLs ending in `/api/site-sync/inbox/`. Multiple URLs are routes to the same Master identity and database. Set the sending interval, delivery route and overdue warning threshold.

In browser mode, a superuser must have a Slave page open. The browser forwards signed batches without receiving the signing token. The Slave accepts a delivery confirmation only after checking the Master signature. In both mode, the browser and server can attempt the same batch; the Master records it once. Master-to-Slave retrieval also uses signed responses.

The Master automatically checks its inbox when its scheduler and worker are active. For development, `send_site_sync` on the Slave and `reconcile_site_sync` on the Master can run a batch on demand.

## Scope of the development implementation

The synchronization registry explicitly lists supported operational fields. Users, permissions, API tokens, configuration, and media files are excluded. Some cable profiles and endpoint types, scoped IPAM records, deletion propagation, and publishing Master-created or other-site records to Slaves are outside the current implementation. The progress percentage counts receipt of queued batches. The Master report and conflict view track their subsequent application.
