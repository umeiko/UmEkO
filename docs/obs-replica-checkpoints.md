# Replicas without a shared persistent volume (beta)

Goal: run a session on ordinary instance-local paths, with PostgreSQL coordinating
execution and Huawei OBS holding committed checkpoints. There is no virtual
filesystem or object-store mount.

The existing shared-volume deployment is unchanged. This option is disabled
by default and is **for isolated beta validation only**. Do not use a production
database or bucket prefix. A first-time OBS registration deliberately refuses
schemas with existing sessions, task records or shared-volume registrations;
there is no automatic migration or in-place downgrade.

## Beta deployment

Install the server with `pip install '.[server,postgres,obs]'`. Use a fresh
PostgreSQL database or isolated schema and a dedicated private OBS prefix.
Both instances must have the same endpoint, bucket, prefix and database; their
data roots must be independent, general-purpose writable local directories.

```sh
UMEKO_REPLICA_MODE=true
UMEKO_EXPERIMENTAL_OBS_REPLICAS=true
UMEKO_DATABASE_URL=postgresql://<beta-connection>
UMEKO_OBS_ENDPOINT=https://<obs-endpoint>
UMEKO_OBS_BUCKET=<beta-bucket>
UMEKO_OBS_PREFIX=umeko-obs-beta
# From secret injection: UMEKO_OBS_ACCESS_KEY_ID, UMEKO_OBS_SECRET_ACCESS_KEY
# Optional: UMEKO_OBS_SECURITY_TOKEN, UMEKO_OBS_CA_FILE
```

Do not set the shared-volume marker IDs in this mode. Use the usual
`python -m umeko.server` entry point. Bucket credentials need read, write and
delete on the beta prefix (startup writes, reads and deletes a small canary).
TLS verification stays enabled. Do not include these values in reports.

Validate the following through both replicas: readiness, submit a harmless
machine task with a small fixture attachment, download its result from the other
replica, restart the worker with an empty *beta* local directory, then continue
the same session or open its temporary workbench link on the replacement.
Export sanitized events from both instances and include the build commit and
failing operation. Do not send environment dumps or capability URLs. See the
[deployment guide](deployment.md) for the diagnostics format.

```sh
python -m umeko.startup_diagnostics < container.log > umeko-startup.json
```

Manual workspace edits (except uploading and attaching files), session clone
and legacy chat skill injection are intentionally rejected in beta until their
file and metadata updates share the same commit boundary. Local Agent tools
still work on the instance filesystem. Snapshots are not yet garbage-collected:
use a disposable prefix and clean it only after the beta is stopped and its
test data is no longer needed. Never apply a staging lifecycle to `sessions/`.

## Contract for the new mode

- Replicas use the same PostgreSQL database and a dedicated private OBS
  namespace. Explicit opt-in at startup; reject mixed storage modes and
  mismatched namespace on the same database. Probe OBS with a short, reversible
  write/read/delete and report a sanitized startup failure, not an empty cache.
- Serialize competing writes through the existing session coordination and
  run owner. Before executing, recover the last committed checkpoint into a
  private local directory. Existing tools continue to use ordinary paths.
- Save API writes before acknowledging them. Save results before announcing a
  successful run. Upload an immutable, SHA-256 checked bundle first; advance the
  authoritative PostgreSQL pointer only if the revision still matches and the
  owner lease is live. Stale owners cannot replace the pointer.
- The web workspace tree, previews (including HTML relative resources), and
  downloads read committed checkpoints, not a replica's execution directory.
  New run files appear after the run publishes its checkpoint. Separate
  requests can see a newer committed checkpoint; unfinished scratch is never
  exposed. Test the same tree and HTML resources against both replicas while
  a run is paused before publication, then again after it completes.
- Keep staged machine inputs available to a different scheduler. Preserve
  attachment IDs and workspace file IDs across instances. Authorized A2A/MCP
  result paths must resolve committed bytes on either replica. Configure a
  dedicated lifecycle for the `staging/` prefix. Keep staged objects for
  longer than the configured task retention (the queue deadline) plus the
  execution timeout and operational headroom. Never expire `sessions/` via
  this rule. A failed admission after upload can leave an unreferenced staging
  object, which this lifecycle collects.
- Preserve the per-session skill snapshot and approval records together, outside
  user-readable surfaces. Never recreate a missing trust record by approving
  bytes from the restored workspace. Do not put keys, environment files or
  provider configuration in the checkpoint.
- Do not automatically replay interrupted tasks. Uncommitted worker scratch is
  lost on failure. Migrate existing local data explicitly before a cutover;
  never silently import competing local copies or enable mixed writers.

## Required before production

- Integrate the checkpoint store with runtime startup, run/workspace boundaries,
  machine input staging, output retrieval, and deletion/retention.
- Test two independent local roots with real PostgreSQL and object storage:
  upload through A, execute on B, read from either, destroy A's scratch, and
  continue from committed bytes. Include stale-write/CAS, OBS failure, malicious
  path/symlink rejection, cross-principal denial and legacy-mode regression.
- Run A2A and MCP against the real server routes through a prefixed proxy; verify
  attachment download, fetched-file persistence, image reads, cancellation,
  and workspace retention. Validate against Huawei OBS in staging before
  production rollout.
