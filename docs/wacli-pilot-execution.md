# WhatsApp pilot implementation record

This is an execution record, not a claim that the pilot is live. Implementation
is in progress. Public admission and outbound messaging must remain disabled
until the acceptance gates in `wacli-pilot-implementation-plan.md` pass.

## Verified environment (2026-11-15)

- Production project: `squire-prod`, `a97a9074-9f2e-495a-ba19-84594c65acbd`.
- Production environment: `e921611e-edc6-44f6-b538-185da4bd4fa1`.
- Frontend service: `app-web`, `db10d96a-e7f4-4255-ac94-4c03b0590644`.
- Custom domain: `app.thesquire.co`; DNS and ownership verified, TLS valid.
- Transport was paired on November 22 and is healthy in capture-only mode; no founder cutover or WhatsApp send has occurred.
- Existing marketing site and staging fleet remain separate.

Required frontend DNS records:

| Type | Host | Value |
| --- | --- | --- |
| CNAME | `app` | `hrl42zw1.up.railway.app` |
| TXT | `_railway-verify.app` | `railway-verify=edb382f2e78286a4745df55840484691a084b7da515fcc54aa9aae62a7bc2ac0` |

## Production resources

| Service | ID | State at last verification |
| --- | --- | --- |
| control-db | `95df0541-8270-4e39-a84e-91e5942c8400` | Database deployment SUCCESS |
| messaging-db | `ebf57ca6-0e7c-426d-98fd-2e38cdb42b8d` | Database deployment SUCCESS |
| litellm-db | `b9520966-65e9-4931-a98b-42c65758de7a` | Database deployment SUCCESS |
| control-api | `e6f51482-3db5-423f-8d76-3a1db48c0641` | SUCCESS; admission closed; reviewed control v5 deployed |
| control-worker | `c5e4b1e8-4fa6-47e8-a6f7-ad1bdfb4ce3e` | SUCCESS; processing disabled |
| messaging-api | `e2471ffb-9747-4e48-8359-9f656a6e3d3c` | SUCCESS; explicit pre-deploy migration |
| messaging-worker | `bdf3a124-3bc3-4c80-befd-fd1f171f9dff` | SUCCESS; outbound disabled |
| trial-proxy | `40a0c990-bb27-4eb4-a46d-e35b7bf384ad` | SUCCESS; replacement credential verified; real scoped gateway turn passed November 22 |
| wacli-transport | `880eca27-7b70-4b62-adf8-e84e465e2bf3` | SUCCESS; paired, capture active; outbound disabled |
| app-web | `db10d96a-e7f4-4255-ac94-4c03b0590644` | SUCCESS; HTTPS 200; operator API paths 404 |

Initial deployment IDs (superseded by the verification update below): control API `a4ce6351-a8e5-4d04-92eb-9e4be6eed836`,
control worker `e70dec68-6bf1-4de3-84b0-a26f5deb6fbd`, messaging API
`201e2828-7459-4b3f-a31f-847e64940d3c`, messaging worker
`46e37af0-5530-4df8-b385-bdc2d573109b`, proxy
`e20cfe49-5078-4c99-948e-44ca1f91fd09`, frontend
`0077bde3-28af-40af-a6c0-740148c3e4e4`. These are initial disabled deployments;
subsequent review fixes are recorded below.

Transport volume `588bc84f-7697-4466-84ad-0e3a671aa28c`: 5120 MB at `/data`,
us-west2, one replica, no sleeping, no deployment overlap. Initial healthy
transport deployment: `5136e9e0-7e40-4ebf-943f-244c3550f47b`; source manifest SHA256
`15cc06a37fbd0f182cb699d9a8ac75d9848a12423ae61c77e18a0f4852957846`.
SSH confirmed IPv4 health and volume ownership (UID 10001). Pairing mode keeps
the private health server running while disabling sync and all send mutations.
The first build failed because an IPv6-only listener could not accept Railway's
IPv4 health probes. The explicit dual-stack listener passed both address families.

## Account setup and human-dependent gates

- Founder confirmed access to the primary WhatsApp phone for linking a device.
- Reserve a consenting second tester who has never contacted the sender; do not
  send a preliminary message to that number before the website acceptance test.
- Resend `auth.thesquire.co` is verified (domain
  `a0061ac1-8814-4969-8fa9-4dea47aa971d`). Sender:
  `Squire <hello@auth.thesquire.co>`. Open/click tracking disabled; TLS enforced.
- A separate sending-only key restricted to that domain is installed in control
  service variables. Setup credentials and generated secrets stay in Git-ignored
  local files; no credentials are recorded here.
- Founder supplied a new workspace-scoped Railway provisioning token. Its
  production authorization check passed and it is installed in both control
  services. Workers remain disabled until the runtime release is verified.
- Actual signup email endpoint returned 200 using the restricted production
  Resend key; Resend reported `delivered` for email
  `01a1e0d6-c73f-772e-acb7-3b75f564f2df`.
- A tiny production model request reached Anthropic but returned 401
  `authentication_error: invalid x-api-key`. Its temporary virtual key was
  revoked successfully. A replacement service-funded key was requested in
  `.env.pilot-setup`; never substitute the founder's private model credentials.

## Founder migration inventory

- Live gateway remains active on its existing host, release
  `v2026.9.24__be3f3d797`.
- Conversation SQLite database is approximately 1.4 GB; use SQLite's consistent
  backup mechanism, not a live raw copy.
- Hindsight also has PostgreSQL data outside `.hermes`, under `.pg0` (about
  528 MB including installation and instances). PostgreSQL tools are version
  18.1.0. Identify the active instance and take a logical database backup.
- `hermes-stall-recovery.service` and `hindsight-healthcheck.timer` are active;
  cutover must prevent an old watchdog from restarting the old writer.
- Source disk has limited free space. Avoid accumulating unbounded snapshots.
- No live session credentials have been converted or moved.

## Provider capabilities established

- Pin wacli v0.26.0, commit
  `535a8b969cc83c3aad57f66be77e8fd4a7fcaaa3`.
- Linux amd64 release archive SHA256:
  `2c28f65e2f9aaf32585288229db1f916c6c5fb5db9513715017d528513604b44`.
- Journal/checkpoint commands run against the actual ARM64 binary locally.
- Production uses `0.26.0-squire.1`: the exact upstream commit plus a checked
  patch that stores live/history provenance atomically. Unpatched/unknown origin
  cannot execute agent tasks. The patch SHA256 and original release hashes are
  recorded in `apps/whatsapp-transport/wacli-release.json`.
- Native incoming mention metadata is absent in this release. Initial group
  triggers use `!squire` and replies; no inferred display-name mentions.
- Pairing, fresh-recipient delivery, and live group round trips remain untested.

## Validation infrastructure

Local PostgreSQL 16.15 was extracted into `/tmp` without system installation.
It listens only on localhost port 55432 and contains separate disposable test
databases for control, messaging, and cross-service tests. Local trust auth is
for this synthetic test instance only and must never become production config.
Tests that require sockets need the appropriate sandbox network permission.

## Tests completed before runtime integration

- Full control suite: 258 passed, 3 optional PostgreSQL tests skipped in that
  invocation. Dedicated PostgreSQL races passed separately: 30 concurrent
  signups admit exactly 20; 30 first turns create one activation; 100 attempts
  admit exactly 75 turns. Timezone-aware timestamp fix included.
- Real Hermes runtime: ten tests passed against the exact 9.24 source, including
  durable scoped HTTP ingress, actual adapter/broker processing, restart
  uncertainty, and approval commands during an active task. All thirteen
  pre-existing tenant test suites passed. The image built and its real-source
  gate passed; initial publication failed because the registry namespace used
  the former repository owner. New publication targets
  `ghcr.io/gitupser/squire/hermes-tenant-pilot`.
- Model proxy: nineteen tests passed. A full local LiteLLM 1.94.2/Prisma/Postgres
  smoke with a synthetic upstream recorded three native Anthropic requests,
  charged cache usage correctly to one shared sponsor team, accumulated $11.52
  in synthetic spend, and rejected the next request with 429 before contacting
  the provider. Prompt/response bodies were not persisted. This involved zero
  paid provider calls. The $10 limit is an accrued spending cutoff with possible
  in-flight overshoot, not an exact prepaid ceiling; requests are concurrency
  bounded and output is capped at 8192 tokens.
- Messaging: 24 PostgreSQL/network cases passed, including concurrent leases/checkpoints,
  scope isolation, readiness, group approval, receipts, deletion, and private
  approval/result release. Further review regressions are being added.
- Transport: 14 Python cases passed using the actual patched executable;
  upstream store and app suites also passed with the provenance patch.
- Real Chromium desktop/mobile acceptance passed with actual control, messaging,
  provisioning lifecycle and Caddy. It covered two signups, first outbound
  verification before inbound, trial activation, replay, scoped recipient
  rejection, owner/admin group approval, private-result release and pause.
  Railway, email, provider, model, and runtime execution were loopback fixtures.
  This does not prove actual Hermes execution or WhatsApp delivery.

## Outstanding release gates

Private registry pull credentials and a valid service-funded model key; actual
runtime canary with restored founder data; phone pairing; final fenced founder
snapshot, migration and rollback drill; fresh customer website signup and actual
WhatsApp receipt; live approved-group isolation; founder soak and staged admission.
Implementation, independent review, synthetic acceptance, image build gates,
production databases/email, and archive restore rehearsals have passed the
checks recorded below. These do not replace the remaining live gates.

References: [Resend verified domains](https://resend.com/docs/dashboard/domains/introduction),
[sending-only API keys](https://resend.com/docs/api-reference/api-keys/create-api-key).

## Verification update: deployed pilot services and migration rehearsal

Commit `51bbc0c` records the signup, lifecycle, scoped messaging, transport,
backup tooling, and browser acceptance harness. Runtime build rc7 and the latest
CI results are recorded below.

Latest verified production deployments (all SUCCESS):

- Control API `f1dbbff6-f8ee-45ac-a395-55e0e53aa51e`; worker
  `ab7a3fe7-7a52-4a69-ac8f-4136ea45b7d5`. Database revision 2 is verified.
  Admission, provisioning worker, and lifecycle worker remain disabled.
- Messaging API `1d70cf11-4a77-45dc-940b-eafb6c4c1d23`; worker
  `60d4722b-1e34-48af-9e14-eb2004e8540a`. Outbound remains disabled.
- Transport `5357d849-f25e-4fec-a67e-9cb0e1e029a3`; attachment and dedicated
  encrypted-backup endpoints installed. Pairing mode and outbound-off verified.
- Web `72c1cd25-bb45-4a2c-b77e-56768aa220ca`; public HTTPS returns 200 and
  the operator route returns 404.

Current checks: control 283 passed including PostgreSQL races; messaging 32
passed against PostgreSQL; transport 19 passed including pinned wacli and both
loopback address families. The browser acceptance harness passed two signups,
first outbound phone challenges, independent runtime/backup capabilities,
approved group participation, private-result approval/release, pause, and mobile
layout. These use simulated provider services, not live WhatsApp or paid models.
An earlier full-suite quota test allowed 100 instead of 75; the isolated test
and complete rerun passed. Diagnostic assertions are retained; root cause has
not been established and this must remain visible during canary review.

The media relay now releases its database connection before transport I/O and
limits concurrent downloads to one per runtime and four per process, with a
fresh authorization check before releasing buffered bytes.

The founder archive restored locally with 25,833 verified file checksums and
seven SQLite integrity checks. All three service PostgreSQL archives restored
into a disposable service. The original Hindsight database also restored: one
bank, 14,324 memory units, 1,132 documents, and 5,228 entities. However, a real
0.9 upgrade rehearsal removed 2,712 memory records. Its preservation gate
correctly failed. The matching-version founder variant described below preserves
these records in the database rehearsal; restored-image canary and recall checks
remain required before cutover. Matching embedding dimensions alone is insufficient: source
embeddings use local BAAI/bge-small-en-v1.5 (384 dimensions), with RRF reranking.

The source agent remains running. Private package pull credentials, a valid
service-funded model key, primary-phone pairing, actual runtime canary, and
fresh-tester WhatsApp acceptance remain required. No live signup-to-WhatsApp
completion or founder migration is claimed.

### Matching-version memory rehearsal and cleanup

The 0.9 upgrade removed exactly 2,712 derived observations; world/experience
facts and surviving memory contents did not change. A separate 0.5.2 rehearsal
kept the original schema head `h3i4j5k6l7m8`, all 14,324 memory units, and the
checked bank/document/entity/content hashes unchanged. The founder will use a
separate image pinned to that memory version and pg0 0.12.3. New-customer images
remain on 0.9. Actual image startup and recall parity are still required.

The copied queue contained 6,766 completed and 224 failed operations, with no
pending/processing work. Keep the memory worker disabled during pre-cutover
checks and recheck the final fenced snapshot rather than assuming this remains
true. The scratch PostgreSQL service and volume were deleted after preserving
the rehearsal reports locally. Its PostgreSQL 18.7/vector 0.8.7 differ from the
source embedded versions; this is not evidence of exact image compatibility.

Founder core (4,375,882,984 encrypted bytes), integrations (628,090,776 bytes),
and reviewed source-mode metadata (8,050,792 bytes) have all been uploaded to
the encrypted backup bucket, downloaded, and verified against their SHA256.
Private decryption keys remain local. Backup worker deployment
`d0c1ab79-fdb6-4fc7-991c-8f8281be35e6` is SUCCESS with retention covering the
founder archive namespaces.

Five additional quota race runs passed. Pilot CI run `43760452229` passed the
PostgreSQL/browser/model-accounting suite and all six service image builds.
Runtime image candidates rc3 and rc4 failed the actual browser build gate;
font-resource mapping and an upstream missing `await` were identified. A new
image candidate must pass before any tenant image is promoted.


## Verified runtime release and current CI

Tag `tenant-pilot-v0.4.0-rc7`, commit
`bf8ed3d2d4cda03d48b59b1cbc4214adb07c2f14`, passed build run
[43762913671](https://github.com/GitUpSer/squire/actions/runs/43762913671).
Both variants launched the actual embedded memory service with Hermes client
0.10.3 and passed HTTP health, bank creation, empty recall, and deletion. Both
also launched Camofox 1.11.2 / Firefox 135 beta.24 and passed the actual page and
snapshot check. This is synthetic image verification, not restored-memory recall
parity or a deployed tenant canary.

Immutable image references in `ghcr.io/gitupser/squire/hermes-tenant-pilot`:

| Use | Digest |
| --- | --- |
| New customers and groups | `sha256:071a77c0a2fd5b2720b6d082a8b47bcc258f4890974f461fc2737bba810572ea` |
| Imported founder DM, matching Hindsight 0.5.2 | `sha256:8570bd6a9803c17c7b631815992782184f16889cd66dedb65e36da58ab3e1c25` |

These are configured as `TENANT_IMAGE` and `PILOT_FOUNDER_IMAGE` on both control
services, together with `PILOT_FOUNDER_BACKUP_BUCKET=pilot-founder-dm-backups`.
The values were initially saved without a deployment and are included in the
subsequent control v5 deployment. Provisioning and admission remain disabled;
private registry credentials are still required before runtime creation.
Registry visibility remains private; organization policy was not weakened.

At commit `c17dfa41cde4c3e327378bc0b3f1f1a2b36d9aac`, all three workflows passed:
[test](https://github.com/GitUpSer/squire/actions/runs/43763705672),
[tenant-image checks](https://github.com/GitUpSer/squire/actions/runs/43763705585),
and [pilot acceptance](https://github.com/GitUpSer/squire/actions/runs/43763705569).
The latter includes all six service image builds and PostgreSQL/browser/model
accounting acceptance. The tenant checks now include 34 migration/backup tests
using actual pinned Hermes source and verified age tools. Local runtime and
migration checks also passed, including restored-home adoption and source-mode
preservation. No actual WhatsApp delivery has been tested yet.


### Admission state regression and deployment

A separate deterministic regression showed that admission could use stale
quota/pause fields when its SQLAlchemy session had loaded the rows before
another transaction updated them. Acquiring the row lock did not refresh those
cached attributes. Admission now explicitly refreshes entitlement and runtime
reads after the lock. Three SQLite and three PostgreSQL regressions verify
spent quota, paused entitlement, and paused runtime behavior. This does not
establish the cause of the earlier HTTP concurrency failure, whose requests
used fresh sessions and whose original row diagnostics were not retained.

Control validation passed 283 tests: 276 in the full-suite invocation, plus all
seven PostgreSQL cases after correcting the test URL to explicitly select the
installed psycopg driver. The initial generic PostgreSQL URL caused seven setup
errors for absent psycopg2; these were test invocation errors, not application
failures. Deployment context manifest SHA256:
`f1530a336d8266a9e9559be496a632ed1c007b13c56226d44924769c40712b96`.
Both control v5 deployments listed above reached SUCCESS.


### Verified historical session provenance

The independent metadata audit found exact Hindsight routing evidence for six
of 174 untyped historical WhatsApp sessions. All six match the already verified
founder DM; actor IDs, display names, and message contents were not used to infer
routing. The offline helper pins both source archives and the reviewed candidate
manifest, re-extracts metadata, rejects conflicts, and creates a separate 0600
database. Thirteen focused tests passed, including standalone WAL-mode output.

The real archive rehearsal exposed and then verified a fix for SQLite journal
checkpointing before publication. Independent immutable reads of the corrected
output show 38 DM, six group, and 168 untyped sessions (212 total), compared with
32 DM, six group, and 174 untyped sessions in the unchanged original. The output
hash is `396d94ad10f0917ce2d82fdbf20c45895ef421e6e8711b73d0ce2774de7a3262`.
It remains an offline intermediate: ordinary private-history remapping must
remove other conversations and old pending operations before promotion. The 168
unresolved sessions remain archived, and full active-history parity is not claimed.


### Standalone migration verification after WAL fixes

The same SQLite lifetime issue affected existing offline history remapping and
cron output. A shared offline writer now commits, checkpoints the WAL with an
explicit busy check, and closes before hashing or publishing the main database.
Regression tests failed before the fix and now cover standalone history removal,
committed-only backup, cron data, actual Hermes group routing, and busy rejection.
The combined migration/backup suite passed all 51 tests.

A separate copy of the actual hydrated archive was then remapped to a synthetic
rehearsal conversation. Immutable SQLite verification found exactly 38 Squire DM
sessions, one active route, zero old pending operations, and no foreign-key
errors. Groups and unresolved sessions were absent from this standalone output.
The source archives remain unchanged. Output SHA256:
`9ebae9649509585eedf496e898283195e439ea75cf05fa9b277243f70902edb7`.
This proves offline transformation behavior, not production identity mapping or
permission to start a migrated runtime. Code is recorded in commit `6226714`.


### Model-accounting CI harness correction

At `215d026`, control and runtime CI passed; pilot acceptance reached all six
successful service builds but its accounting proxy could not bind fixed port
58748 on the runner. The process had exited, but the harness retried readiness
until timeout and cleanup masked the original error. The test harness now uses
OS-assigned ports and inherits a continuously reserved dual-stack listener through
CLI migrations, detects terminal child exit immediately, and safely reaps exited
or unresponsive children. Production listener behavior is unchanged and remains
covered by its IPv4/IPv6 test.

All 22 proxy tests passed. An actual local proxy/Prisma/accounting run also passed
while ports 58747 and 58748 were deliberately occupied: three synthetic requests,
shared team spend 11.52, subsequent 429 budget denial, output capped at 8192,
no persisted prompt bodies, and zero paid provider calls. CI is rerun for this
harness-only correction; there is no production redeployment for it.


## Live credential and cold-canary follow-up

The user-provided GitHub credential was retrieved after reconnecting the browser,
verified as `read:packages` only, and successfully fetched both immutable runtime
manifests. It is installed in the two control services; the registry credential
is not injected into tenant environments. Control API deployment
`6e011ce4-8298-48c2-a7a3-237bac99dce9` and worker deployment
`a4e0fa23-674e-47ff-bd6f-99534e553f86` reached SUCCESS with admission/workers
still disabled. The user-identified Anthropic key in ignored `env.ignore` is
identical to the already deployed key; both read-only validation endpoints
returned 401 `invalid x-api-key`. A replacement was requested, without exposing
it or spending tokens. The second tester invitation is saved privately and has
not been delivered or consumed a seat.

A private standard canary was created as service
`2dc2ff7e-aa9e-4b1f-b028-673a90702b66`, volume
`60faaf0d-acc1-4212-adc4-461939c5e3fc` at `/opt/data`. It has no production
broker binding, no model key, no account socket, and unreachable loopback
broker/control URLs. Deployment `21d854a8-e0aa-450a-b92a-59cba2de13c4` pulled rc7
successfully and verified memory/browser/web health, exact package versions,
sealed credentials, mounted storage, and empty queues. Its gateway failed the
actual startup parser because `home_channel.platform` was absent. The gateway
was stopped while both new-runtime and founder configuration writers were fixed;
168 actual-source overlay/transform tests now pass, including the reproduced
startup-parser regression for DM and group runtimes.

A separate actual-source investigation found that persisted running intent could
let upstream s6 start another gateway before Squire's validated entrypoint.
Patch 008, first built as rc8, skips that reconciliation only for scoped Squire
runtimes; all six actual-source behavior gates pass and legacy behavior remains.
The combined rc9 candidate must pass its build and actual cold-start/restart
checks before replacing the configured rc7 images. Neither rc7 nor rc8 is
accepted as the final provisioning image on this evidence.

An empty founder-canary service `59d36ae4-d735-4eca-ae2b-629d48860e57` with
20-GiB volume `d9bd5001-b920-4969-99e7-8d28c6e06b31` is reserved for the scoped
restore rehearsal. It has no image yet and its start command is `sleep infinity`.
No source credentials, source agent state, or live routing has been changed.

### rc9 deployed canary evidence

Release `tenant-pilot-v0.4.0-rc9`, commit
`459f5c6b1da0ff9759d58a2aa3368c6f69b93c37`, passed
[both image builds](https://github.com/GitUpSer/squire/actions/runs/43815442682),
[control tests](https://github.com/GitUpSer/squire/actions/runs/43815449109),
[runtime checks](https://github.com/GitUpSer/squire/actions/runs/43815449223), and
[pilot acceptance](https://github.com/GitUpSer/squire/actions/runs/43815449077).
It includes the actual-source gateway ownership guard and the home-channel
platform parser correction. Both private registry manifests were fetched and
their immutable digests verified:

| Variant | Digest |
| --- | --- |
| Standard | `sha256:9bb726217f2fd65bf68f64093191e4ad0e91ebe9edf689de2f9c93ce63a90150` |
| Founder | `sha256:5139a5ad640ced720e35b92b428731c953f4bfa91a6eabb169b4c6ab5671ae6f` |

Standard deployment `046e608e-b58b-40e3-84e2-9a428ade3f5b` passed cold startup
and restart on its dedicated volume. A synthetic event accepted through the real
ingress remained byte-for-byte unchanged across restart with model readiness
false. Persisted running gateway intent was deliberately present before restart;
exactly one gateway started. Profile and initialization hashes were unchanged.
Cleanup removed only that synthetic event, and a fresh runtime probe confirmed
zero inbox/outbox/tool rows, live adapter, healthy browser/memory/web services,
the correct packages and scoped configuration, and tmpfs-backed secret links.
These checks made no model requests and sent no customer messages.

Founder deployment `92b241d4-7a85-4e34-b1a2-32b9325888a4` pulled the rc9 founder
image. A positive-list rehearsal home and the verified logical memory dump were
restored to its isolated volume, without owner credentials or active schedules.
The real Hermes Hindsight client recalled a known source fact using local BGE
embeddings and RRF. All 15 table content fingerprints, schema and bank identity,
and queue counts remained unchanged: 14,324 memories, 1,132 documents, 5,228
entities, and zero pending/processing operations. This first recall used an
explicit isolated API/cluster. Normal entrypoint adoption and the native pg0
restart lifecycle are still separate acceptance checks; the source agent remains
the live owner. Control provisioning image references remain rc7 until these
checks are completed; admission, workers, and outbound remain disabled.

### Native database restart defect and rc10 follow-up

The founder's default-image startup exposed a reproducible upstream pg0 defect:
its saved PostgreSQL PID had been reused by Node in the new container. With no
postmaster PID file and no listening database, pg0 0.12.3 nevertheless reported
the database running. The newer pg0 0.15.1 checks health in `info()` but still
rejects a recycled live PID in `start()`. The earlier standard restart happened
to pass; it does not exclude this failure. Neither rc9 variant is accepted for
final provisioning on this evidence.

Commit `2293590a9f0cdf882475ee54ad538d40e1da52ce` adds an API-lifetime startup
lock and verifies actual PostgreSQL ownership before startup. It archives only
proven stale `instance.json` metadata after a clean stop, preserves verified
same-cluster PostgreSQL for API-only recovery, and rejects ambiguous state. It
does not signal an unrelated PID or alter database, WAL, or postmaster PID
files. A stale remaining postmaster PID file requires operator inspection.
Twenty-three focused regressions and the credential-wrapper suite passed;
independent review also checked 16 configuration cases against both exact
Hindsight parsers. The image build now tests an actual live-PID collision,
lock exclusion across exec, preserved database identity and bank contents, and
successful recall after restart in both variants. rc10 must pass those builds
and deployed canary checks before promotion.

Two operator configuration issues were also verified and documented in the
runtime canary runbook: redeploy reused the previous startup snapshot, and an
explicit Squire entrypoint override bypassed upstream's privilege drop. The
canary now uses the image's default startup path. Ownership repair touched only
generated canary files and left their bytes and all promoted source-file hashes
unchanged. Before the restart defect was reproduced, the native API recalled
the known source fact with all 15 database fingerprints unchanged. The original
source agent has not been fenced or modified.

### rc12 accepted images and November 22 verification

Tag `tenant-pilot-v0.4.0-rc12`, commit
`e699de6af069c4549525e4020f3942167c23e05a`, passed
[both published image builds](https://github.com/GitUpSer/squire/actions/runs/43823409626),
[control tests](https://github.com/GitUpSer/squire/actions/runs/43823416216),
[runtime checks](https://github.com/GitUpSer/squire/actions/runs/43823416317), and
[pilot acceptance](https://github.com/GitUpSer/squire/actions/runs/43823416119).
Both actual image builds exercised the live-PID-reuse restart gate. The complete
overlay/restored-home/pg0 suite passed 190 tests. rc10 was stopped by a unit test
scanning unrelated protected CI processes; the fixture was isolated without
weakening production checks. rc11 was stopped by the new helper's missing Git
executable bit. Both issues are corrected in rc12.

Accepted repository: `ghcr.io/gitupser/squire/hermes-tenant-pilot`.

| Variant | Verified immutable digest | Canary deployment |
| --- | --- | --- |
| Standard | `sha256:36f7a613c32c883faf0a2ac46de995999cdf10a4dec160d7b83b5edde24a67c2` | `5ea1aa3f-3b43-44ea-a502-8148b77fbf1b` |
| Founder | `sha256:89ee116638a88278b938f157c109d39b8783107210842c3973b224f1413a29d2` | `479db86a-debd-45c5-ae7a-8c4c2eb3ef03` |

The standard canary preserved its exact synthetic pending inbox row, profile and
initialization hashes across a full container restart with persisted running
gateway intent. Only one gateway started. Exact-event cleanup returned all three
queues to zero; fresh November 22 health/readiness checks passed.

The founder canary recovered the preserved stale-PID failure automatically,
then passed another full container restart with a changed PID1 start time and a
second automatically archived metadata file. The real Hermes client recalled
the known original fact among 50 results using local BGE384/RRF. All 15 table
counts and full-row fingerprints, schema, original bank identity/revision, and
operation queues remained unchanged against the verified restore: 14,324
memories and zero pending/processing operations. The fresh probe confirmed one
ready gateway, healthy memory/browser/web services, correct scope and mounted
storage, tmpfs secret links, and zero runtime queues. No owner credentials,
model calls or live deliveries were involved. The original source gateway,
memory daemon and browser were independently checked active on November 22.

The rc12 digests are now selected as `TENANT_IMAGE` and `PILOT_FOUNDER_IMAGE` on
both control services. Admission, provision worker and pilot worker remain
disabled. The migration journal now requires a verified 24-hour founder soak
before the reserved tester flow; fresh website first-contact evidence remains a
mandatory subsequent gate. This removes the previous circular dependency
without treating an existing-contact or synthetic send as fresh delivery.

The service-funded Anthropic key in `env.ignore` still returned 401 on November
22. A replacement and readiness to link the primary WhatsApp phone were
requested together. The saved tester invitation remains undelivered and valid
until November 30; it has not consumed a seat. Model-backed runtime acceptance,
phone linking/capture, final fenced founder import and integration checks, live
groups/media, rollback/soak, and the fresh-recipient signup test remain required.

Control API deployment `dcf1e98a-30d6-4981-b17d-1175b0389ca8` and control worker
deployment `914d1b24-3a5a-447c-81fc-d1924c8d5832` reached SUCCESS with the rc12
image settings. The public pilot app deployment
`d514b88e-8fb7-4682-8c06-a536e5c54de6` adds internal `/trial` and `/trial/` aliases
and explains existing-customer sign-in versus private invitation signup. Live
HTTP checks confirm both aliases and root serve the exact reviewed HTML with
200/no redirects, `/api/v1/me` remains 401 without authentication, and operator
and unknown routes remain 404. No email or WhatsApp message was triggered.

The existing `thesquire.co` marketing site is hosted by service
`3a279bbd-0bc6-4eac-8e65-cee9b90c5139` in project
`ddbcfda7-e6f6-47a9-87cd-903b6efeb8c6`, environment
`0923ea14-9a5e-4d87-990b-be31e5bc76ed`. Its prior live HTML/CSS matched the
repository baseline byte-for-byte. Deployment
`6b6df147-0743-42cd-bbb9-259e76abd646` adds only a discreet pilot sign-in link;
live HTML matches the reviewed source and the waitlist remains intact. The
pre-existing staged patch `a6b229b1-c064-4103-9db5-3cc15b464fde` was not applied
or discarded. Build contexts contained only public site files, Caddy config and
Dockerfile; manifest hashes are
`66c84ca8c04ac6ab619fd23840bba9852da01795697227fb989edf3afd65da49` (pilot) and
`b1febb92bd48e246e47928481c63b71d97dbb42660ccf211325ca6be8fc9732e` (marketing).

### November 22 phone linking, funded gateway turn and transport recovery

The replacement Anthropic credential authenticated successfully and was installed
only in the trial proxy, deployment `802b3eef-76b8-42ab-8f22-a5516d1afeab`
(SUCCESS). The isolated standard runtime received a separate 30-minute virtual
key with a non-resetting $1 cutoff and one-request concurrency. Its messaging
and control endpoints pointed to a loopback-only operator sink; it had no
production bindings or WhatsApp delivery route.

The actual Hermes gateway on rc12 deployment
`842fc8a3-80bf-4b14-af4d-5697c7a623d0` completed one synthetic event, returned the
exact expected reply, invoked zero tools, and recorded one accepted outbox
response. Replaying the identical event left both ledgers unchanged for ten
seconds. The proxy recorded one successful native Anthropic generation costing
$0.0565615, plus two zero-cost budget denials from auxiliary session-title generation;
these are not three successful model calls. Correlated gateway logs identify
the title requests, and deployed proxy code counts in-flight reservations
against the same budget. The exact retry attribution was not retained. No further successful generation appeared after
replay. Spend-log message/response columns were empty. The temporary key was
revoked and its alias lookup returned no keys. Cleanup deployment
`089f0540-8e17-4776-8139-0d1d78ee1974` is healthy with no model credential and
both endpoints restored to unused loopback port 9. Completed synthetic ledger
records are retained as evidence. This is a real model/gateway proof, not a
WhatsApp delivery proof. The operator helper has 38 contract tests, including
strict validation of Hermes' generated, secret-free environment-key metadata.

The founder used the primary phone to link the new device in a private terminal.
Initial app-state sync warnings were followed by successful authentication.
Capture-only reconnection verified an authenticated, non-revoked session, exactly
one sync process, no store/capture errors, and a reconciled ingest checkpoint.
Pairing mode is off, retention is on, generation remains 1, and transport plus
both messaging services remain outbound-disabled. Final transport deployment
`2dcbec2b-5341-4409-976e-d2e8b55dd118` reached SUCCESS. The source agent remains
the sole sender. Current connectivity is not a live-message roundtrip claim.

The first encrypted transport archive correctly failed offline verification due
to unmanifested SQLite WAL/SHM sidecars. Snapshot copies now finish in standalone
DELETE-journal mode before hashing; live source journals are unchanged. Archive
creation rejects extra files, verification uses immutable closed connections,
and offline restoration checkpoints/closes the generation-fence updates before
publishing its copy. A fresh 2,069,176-byte archive with SHA256
`5727e4e4977be0befc73f34280518199d8d342aea37a47cff4a9635f74b4c262` passed cloud
upload/download, authenticated decryption, all three SQLite integrity checks,
and offline restoration. The restored session/store hashes were unchanged;
only its separate ledger advanced to generation 2, disabled outbound and
quarantined interrupted sends. That copy was never connected.

Daily backup worker deployment `34b421b4-fb14-4107-95da-a4bfda5ce95f` reached
SUCCESS with the private transport backup URL and dedicated backup principal.
Its 03:00 UTC schedule is unchanged; the first scheduled transport run has not
yet been observed. The successful recovery evidence above came from the manual
cloud roundtrip. Independent transport/migration/backup checks passed 54 tests
with two external-gate skips. See `runbooks/transport-capture-recovery.md`.

Runtime backup review separately found unclosed SQLite snapshot handles and an
incorrect unversioned PostgreSQL tools path. The reviewed repair materializes
SQLite WAL contents in standalone copies and derives matching PostgreSQL tools
from the verified live server executable. Stopped or unresolved clusters fail
closed rather than being silently omitted. Nine regression tests pass. Actual
standard-canary preparation as runtime UID10000 produced eight standalone SQLite
snapshots and a PostgreSQL archive; a temporary restore matched all 22 table
counts and full-row hashes. The founder canary's managed PostgreSQL component
independently matched all 15 tables after restore. Its stopped reference cluster
was untouched, so this second result is explicitly a component proof, not a
full-volume founder backup. Both sources remained unchanged, and both temporary
restore databases were removed. No provider calls were involved.

The standard and founder archive checksums are respectively
`63c362f1dfeb6fa403c72136e618ed11c8fbd384c8588ddbc0aed8b62e3ea47f`
and `7267b8f1cf148af36051cf74a050f7b7b360742a0fd6332eda8acb99e6927101`.
The new operator helper tests are included in runtime CI; their combined run
with runtime backup tests passed all 51 tests. Refreshed runtime images are
required before founder cutover.

Admission/workers remain closed. Final founder import and integration checks,
approved live groups/media, rollback/24-hour soak, and the reserved fresh
website signup remain outstanding; the tester invitation is still undelivered.

### November 22 rc13 promotion and single-window preparation

Both rc13 builds at `c1b209a` passed CI and registry manifest verification.
The standard digest is
`sha256:5da36a0088962e8e965ccc7d326d65c3e350a28db0eca4d336e9c0f29bca5352`;
the founder digest is
`sha256:c078f6dd9172868c5e1467540aaabbdf9c95ece714686cc48afb8cb677f92c2e`.
Canary deployments `abc213f5-b980-4e14-9f9f-a0caabc15619` and
`70f4ff12-b8e7-4229-a9d7-c3da43306a18` reached SUCCESS. Readiness checks
confirmed one gateway each, browser/memory health, the expected mounted home,
and no model credentials. Control API and worker deployments
`b5533787-03fb-490d-9482-a2d9dd41aae0` and
`c6f07dcd-7dfa-4715-b05e-2f539366a39e` reached SUCCESS selecting these images;
admission and workers remain disabled. The installed backup helper matches
the reviewed source in both images. Its packaged standard-canary execution
produced sixteen standalone SQLite snapshots and one PostgreSQL archive;
that count includes synthetic operator-proof stores.

The founder selected one migration window. A distinct empty service and 20 GiB
volume were prepared on the founder image, with `/bin/sleep infinity` and no
gateway, credentials or customer data. The owner completed email verification;
a read-only query confirmed one verified account and an active session, with
no tenant or admission. The signup page's paused-admission response is the
intended hold and does not invalidate that sign-in.

An isolated rehearsal exercised the actual migration journal and fence/rollback
functions against disposable local systemd services. Five persistent guards
blocked restarts; the replacement stopped before the four previously active
services restarted; the originally inactive service stayed inactive. Fixture
SQLite data and crontab were preserved and all fixture units/processes were
removed. This used the WSL system manager and a private crontab shim, not the
production user manager. It establishes isolated rollback behavior, not a
production cutover or rollback.

Provider-shaped disappearing-text and image fixtures exposed a remaining media
gap: wacli dropped the provider expiry metadata. Expiry propagation and checks
through capture, queued processing, media access and replies are being repaired.
The media preflight remains unpassed. No source fence, account binding, live
customer send or tester contact has occurred.

The expiry-aware message service subsequently passed all 45 PostgreSQL tests,
including revision-1 upgrade, expiry during send and uncertain-outcome
preservation. Local browser acceptance passed signup, first outbound codes,
private/group isolation and approved result sharing. The runtime checks now
cover queued work, replies and both completed and interrupted media-cache files.
The stricter contract requires explicit ordinary-message expiry nulls; deployment
must hold capture while consumers and the patched producer are upgraded.

A manual run of the deployed backup job on November 22 at 18:01 UTC produced
fresh control, messaging, model-proxy and transport archives with no failures or
expired-object deletions. All four passed cloud download, decryption and
manifest checks; the transport's three SQLite stores passed integrity checks.
The PostgreSQL archives were listed with matching server tools during creation;
this new snapshot has not undergone a full database restore. The linked device
remained connected with one sync process, no capture/store errors and outbound
disabled afterward. This manual job does not establish scheduled execution.

Actual rc13 images lacked faster-whisper and cached weights, so attachment-routing
tests alone had not established voice transcription. An isolated, temporary
installation on the standard canary verified the founder's local/base approach:
faster-whisper 1.2.1, CPU int8, pinned model revision
`ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66`. A 13-second public upstream speech
fixture converted to Ogg/Opus transcribed in 3 seconds with network calls blocked
and model hashes unchanged. Process peak was 618 MB; combined container peak
was 2.96 GB under its 4 GB/2 CPU allocation with Hindsight healthy. Temporary
files were removed and the production venv was unchanged. The reviewed image
change bundles this dependency and read-only model. Packaged-image verification
subsequently passed as recorded below; live founder voice acceptance remains
outstanding.

### November 22 rc15 deployment and handoff preparation

The rc14 build caught a missing Docker-context allowlist entry for the new STT
smoke fixture. Commit `d8ccbb9` fixed that entry; fresh rc15 tags passed both
image builds and registry digest verification. Standard digest
`sha256:33a684db7deaca23e8098abbeff57211fa3bbd8c27c4aabf50e75f2e2cf5878e`
and founder digest
`sha256:71357fa3298a771007c78fe2e5c2e8e31a10e9c306aed39c0daeee97670c9f33`
are deployed successfully to both canaries and the empty sleep-only founder
target. Control API and worker now select these images; live readback confirms
admission and both workers remain disabled.

Both packaged canaries passed runtime health, single-gateway, memory-version,
mounted-home and tmpfs-secret checks. Their packaged Ogg/Opus speech fixture
transcribed locally as UID 10000 with network calls blocked and model hashes
unchanged. Standard/founder elapsed times were 3.48/3.37 seconds; combined
container peaks were 2.23/2.03 GB under each 4 GB allocation. No funded model
request or WhatsApp send occurred in these checks.

The expiry-aware API and worker deployed successfully with schema revision 2
and installed module hashes matching reviewed source. The patched transport
deployed with wacli `0.26.0-squire.2`. It now runs one connected sync while
capture and outbound remain disabled. A 56-second observation verified unchanged
message/receipt ingestion checkpoints, retention state and send records, with
the same paired identity, generation and activation boundary. This collects
handoff traffic without processing it; it is not a live messaging acceptance.

The migration import now accepts bounded source-handled message IDs and records
payload-free completion identities under the normal deduplication key. It uses
the ingestion transaction lock and refuses conflicting scopes or prior event
dispositions. PostgreSQL checks passed all 61 messaging tests, including alias
replay and atomic conflicts; a focused follow-up also proved completion IDs
survive retention and suppress late replay. Source reconciliation must still
establish which IDs were actually handled before capture can resume.

Read-only source checks found no active agents, queued bridge messages, live
turn leases, suspended/resumable turns, pending deliveries or running cron work.
All 35 delivery obligations were delivered; the seven not directly matched to
individual inbound IDs predate the proposed replay window. Repeat these checks
immediately before fencing and reconcile the final snapshot; current idleness
does not establish the future boundary. Source services remain live, founder
imports remain unapplied, and the reserved second tester remains untouched.

Commit `89b0481` fixes group claims waiting behind ordinary work before a runtime
exists. Only live scoped claim controls bypass pending message order; an active
processing lease, expiry and fresh administrator checks still apply. Operator
imports can preserve the existing group's verified participation mode without
changing the public administrator approval rules. All 70 messaging PostgreSQL
tests passed; both installed service packages match that commit, with schema 2,
provider paused, outbound disabled and no bindings or queued sends.

Founder preparation preserves the original private model/authentication and
scheduled-job overrides. The service-funded customer pool remains separate.
The combined offline home rehearsal promoted 352 files, kept all seven jobs
paused and verified the same weekly self-context output selection. Current rc15
founder recall found the known source fact with all 15 table fingerprints
unchanged. These use rehearsal data, not a final fenced import. The final
snapshot must still capture current files, job state and approved project work.

One browser CI run failed because its messaging listener collided with a port
in Linux's ephemeral client range. Test servers now use 18740–18744. Local
browser acceptance and all subsequent CI workflows passed, including the two
synthetic customer signups and group/private approval flows. No real tester was
contacted by these fixtures.

### Founder migration window, November 22

The original source gateway, watchdog, memory API, browser service and crontab
are fenced. Its independent PostgreSQL process remains available for verification.
The final encrypted snapshot was authenticated locally and after a cloud
roundtrip. The private runtime received 39 positively identified DM histories,
one active route, seven paused jobs, and the reviewed owner files and checkout.
All 15 memory-table fingerprints match with the source database timezone,
America/Los_Angeles. Source and target collation differ; identical
locale-sensitive sorting is not established.

The founder DM binding and 27 source-handled receipt tombstones are imported.
Three pre-binding ignored observations were reconciled under exact row and
source-evidence guards; their IDs and timestamps were retained. Capture and
both outbound switches remain held. The selected group is not imported yet,
and the reserved second tester remains untouched.

First boot exposed two compatibility issues. Upstream startup appended a local
API key to the restored `.env`; an exact-byte comparison proved that this was
the only changed file, and only its reviewed checksum was updated. The existing
credential sealer, private scope, paused jobs, timezone and Codex gateway
readiness then passed. The older memory library ignored `CODEX_HOME`, reading
the preserved CLI store instead of Squire's existing access-only credential
export. Release rc17 patches both older readers and derives a missing account
ID from the same selected token. Focused tests and independent review passed;
the image build and live memory verification remain pending at this checkpoint.
Original restore evidence remains tied to rc16; adoption of rc17 requires an
explicit image and writer-scope amendment, followed by fresh acceptance proofs.

Live private/group/voice acceptance, schedule resumption, founder soak and the
fresh website signup-to-first-message test are still outstanding. Deployment
success alone does not complete these checks.

### Resumed November 29

Fresh checks after the interrupted session confirmed the original source fence,
one connected collector, unchanged ingestion checkpoints, capture and outbound
disabled, and an empty messaging outbox. The held journal contains one owner
status-check message from November 23; it has not been marked handled or dropped.
Both rc17 canaries passed their runtime and installed credential-reader checks.

The elapsed week exposed a separate refresh bug: the secret watcher resealed
`auth.json`, but only `.env` changes triggered memory credential regeneration.
The owner gateway had a fresh token while the memory export was expired. Rc18
includes both files in the existing rewire trigger. Seven focused tests and the
existing Hindsight environment and boot suites passed; the new polling-loop
regression fails against the old script. Its image build and actual owner memory
checks are pending at this checkpoint.

The owner's OAuth state has changed since the original fence. A rollback must
first fence the target and reconcile its latest owner credentials into the
source, preserving the original source credentials separately; blindly restarting
the older source copy may use an already rotated refresh token. No source
credential changes have been made. The reserved tester's invitation must also
be checked or reissued after the founder soak, since the original expiry may
precede that test.

The imported founder's backend `connected_provider` label remains empty because
the current owner-provider proof compares only the older singleton credential,
while Hermes uses a newer credential-pool token. This does not affect the
explicit `imported_active` policy or pilot UI: private-provider treatment and
admission use the verified runtime model readiness, and no trial key is minted.
The singleton-only comparison is a separate follow-up for ordinary BYO handoffs
that encounter this token state; no provider callback was fabricated to mask it.

Rc18 subsequently passed CI, both installed canary checks, and the actual
founder's runtime and memory checks. The source and local journals now agree
on the reviewed rc18 image amendment and `target_imported` stage. All 15 memory
tables matched the final source before capture resumed; known-fact recall
returned 48 results without a probe model call. The founder memory bridge uses
the owner's available `gpt-6-astra` model. Control API and worker also deployed
the matching configurable Codex default, with admission still closed.

Existing capture resumed without relinking or resetting its checkpoint. The
held November 23 owner status message processed normally and its reply is
queued with zero send attempts. Both outbound layers remain disabled and the
provider remains paused. Skim Butler's binding was imported with its original
replay boundary and `all` mode. Its first claim expired without an incoming
claim message. Explicit renewal now rotates only an expired, unused claim's
nonce and expiry, preserving its identity and the imported binding. Ordinary
retries remain idempotent; genuine owner/admin and capacity checks still govern
activation. The messaging suite passed 79 tests; three PostgreSQL-only tests
were skipped locally. No live group, private-message, or voice acceptance is established
by these deployment checks. All seven founder jobs and the memory worker remain
paused pending the remaining cutover checks.

Before resuming memory processing, a read-only reconciliation confirmed all
7,223 original async-operation rows remain unchanged (6,993 completed, 230
historical failures). Two new pending rows form the retain child/batch parent
for the newly processed owner message. Normal worker processing can drain new
work without retrying historical failures. Cron restoration must use explicitly
future `next_run_at` values for the four formerly enabled jobs: the upstream
resume command preserves overdue times and could trigger catch-up. The other
three jobs, original model overrides and historical delivery ledgers stay intact.

### Founder WhatsApp delivery, November 29

The approved Skim Butler claim provisioned a separate group runtime. Its first
ordinary message activated service-funded inference. The private runtime used
the founder's Codex access. The replacement sender is live and the original
source is fenced. A group membership lookup initially stopped the collector just
before dispatch. Wacli 0.26.0-squire.3 now fetches fresh membership over the
running collector's connection. Both previously queued group messages went out
on their first scheduled retry after that deployment. Each received delivery
receipts from two participants.

The founder confirmed all three live checks on the phone. Editing the group
prompt produced two committed observations of the same incoming message ID,
one runtime execution, and one accepted reply. The private text reply had a
read receipt. The voice note produced a transcript preview and the requested
answer, each with a read receipt. The nearest saved source check preceding the
group prompt fell 39 seconds outside the journal's five-minute window. The
functional checks passed; formal activation needs a freshly bracketed group
turn. The customer website first-contact test follows the founder soak.

The follow-up WILLOW57 group turn satisfied the live cutover checks. The founder
saw one reply before editing and zero additional replies. The source remained
fenced across the test, and both migration journals recorded active founder
service at 2026-11-30 06:02:10 UTC. The earliest 24-hour soak completion is
2026-12-01 06:02:10 UTC. It also requires a successful scheduled job and a review
of message delivery and isolation. Admission remains closed.

The memory worker drained eight new operations without retries and preserved the
7,223 historical rows. Sentry triage, the hotel price watch and weekly subscription
review resumed at future run times after their integrations passed. Daily
reflection remains paused because its configured Anthropic model has no usable
owner credential.
