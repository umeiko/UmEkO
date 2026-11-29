# Replicas without a shared persistent volume (draft)

Goal: run a session on ordinary instance-local paths, with PostgreSQL coordinating
execution and Huawei OBS holding committed checkpoints. There is no virtual
filesystem or object-store mount.

The existing shared-volume deployment is unchanged. An explicit injected
object adapter now enables integration tests through the real app lifecycle.
The absence of operator configuration, portable workspace edit and retention
coverage, and protocol acceptance makes this branch **not ready to deploy**.
Do not disable volume checks on the current server.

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

## Required before merge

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
