# Site synchronization

Enable the experimental synchronization service by setting `SITE_SYNC_MODE` to `master` in the central installation and `slave` at a participating data center. Use separate PostgreSQL databases. Run the Django migrations on each installation before enabling its background workers.

## Master

Set `SITE_SYNC_IDENTITY` to a UUID for the central installation. From the superuser menu, open **Site synchronization** and register each Slave with its own UUID and a unique shared token. The token is encrypted at rest using the installation's `SECRET_KEY`; the form does not redisplay it. The two-way setting permits a Slave to retrieve Master edits to supported records originally owned by that Slave. Enable **Publish shared inventory to this Slave** to distribute supported records from the Master and other sites. Enable cross-site editing separately to allow writes to other owners’ records.

For browser relay, set `SITE_SYNC_RELAY_ORIGINS` to the HTTPS origins of the permitted Slave installations. Include only the scheme, host and optional port. Use normal HTTPS certificate verification.

## Slave

Open **Slave synchronization settings** in the superuser menu. Set the Slave identifier, the Master identifier, the shared token, and one or more HTTPS URLs ending in `/api/site-sync/inbox/`. Multiple URLs are routes to the same Master identity and database. Set the sending interval, delivery route and overdue warning threshold.

In browser mode, a superuser must have a Slave page open. The browser forwards signed batches without receiving the signing token. The Slave accepts a delivery confirmation only after checking the Master signature. In both mode, the browser and server can attempt the same batch; the Master records it once. Master-to-Slave retrieval also uses signed responses.

The Master automatically checks its inbox when its scheduler and worker are active. For development, `send_site_sync` on the Slave and `reconcile_site_sync` on the Master can run a batch on demand.

## Scope of the development implementation

The synchronization registry explicitly lists supported operational fields. Users, permissions, API tokens, configuration, and media files are excluded. The registry covers core DCIM, rack dimensions and classifications, installed modules and their bays, device and module templates for ports, interfaces and bays, nested inventory items and their templates, cooling connections, primary IPv4 and IPv6 addresses, device out-of-band addresses, patch-panel port mappings, selected cable profiles and endpoints, scoped prefixes, address aggregates, ASNs, VRF route targets, and interface VLAN assignments, physical and virtual circuits, power feeds, wireless LANs, interface memberships and links, and virtualization clusters, host assignments, VMs, VM interfaces and virtual disks. Deletions are retried when dependent records would otherwise be deleted or detached. Wireless authentication settings and keys remain local, as do unsupported relationships. Tags and their assignments synchronize for supported operational objects. Tag eligibility settings remain local and are enforced when applying an incoming assignment. The progress percentage counts receipt of queued batches. The Master report and conflict view track their subsequent application.

VLAN translation policies, their rules and interface assignments synchronize alongside VLAN inventory. FHRP groups, member interfaces and virtual addresses synchronize. FHRP authentication settings and keys remain local. Application services, templates, protocol and port mappings, and address assignments synchronize with their parent devices, virtual machines or FHRP groups.

## Custom field values

Set `SITE_SYNC_CUSTOM_FIELDS` on each participating installation to map supported model labels to the names of operational custom fields to synchronize. For example, `{'dcim.device': ('operational_reference',)}` enables that value on devices. The destination requires an active custom field of the same name and type. Unlisted values remain local. JSON values are limited to 16 levels and 4,096 values. Object and multi-object values are sent as synchronization IDs and require an eligible, synchronized target of the same model on the destination. New records can be created before their optional references arrive, then completed on a subsequent pass. Required references need a destination record before the new record can pass local validation. Enable this feature after upgrading the participating installations.

## Rack reservations

Set `SITE_SYNC_RESERVATION_USER` to an existing local username on each installation that receives rack reservations. New replicas are attributed to that account, and updates preserve the existing local attribution. User identities and accounts are excluded from the payload. Without local attribution configured, reservations remain pending. Conflicting or invalid rack units are reported as reconciliation conflicts on the Master.
