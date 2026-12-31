# Fenced Shard Ownership Lab v0.1.0-preview.9

This source preview adds a simultaneous stale-owner and current-owner exercise to the synthetic majority-recovery fixture. It uses the existing .NET 11, PostgreSQL and etcd contracts. The previous worker's request waits through majority recovery and committed cutover. Both write transactions wait before the same shard lock and start competing when the controller publishes one release marker.

| Check | Expected result |
| --- | --- |
| Acquisition without an etcd majority | Explicit failure |
| Previous fence after committed cutover | `STALE_FENCE`, no receipt and no effect |
| Higher, active fence | `APPLIED`, exactly one race effect with delta 67 |
| Same business identity and delta | `REPLAYED` with the original receipt |
| Independent SQL history | Six total effects and total 232, including one effect from the race |

The [runbook](RUNBOOK.md#majority-recovery-race) shows the command and where to find the JSON record. The integration runner exits 0 after a complete PASS and nonzero on failure. The CLI reports expected logical outcomes in JSON even when its process exits 0. Inspect `status` rather than treating exit 0 as a successful write.

## Upgrade from preview.8

Download the source ZIP for this release and compare its checksum. Build it with SDK 11.0.100 using the [source quickstart](../README.md#quickstart-from-source). Use a new output directory and a fresh, owned fixture run. Add `--quorum-recovery-race` to the integration command to select the new case. Existing commands, the sink schema, and the original fixture mode require no migration.

This release supplies source and its checksum. The older [preview.8](https://github.com/pouriajamali/fenced-shard-ownership-lab/releases/tag/v0.1.0-preview.8) release supplies separate historical Windows/Linux binaries, build provenance, and signed checksums.

## Scope

The exercise runs a real three-member etcd fixture and one PostgreSQL sink on a single host with synthetic inputs. The barrier coordinates application transactions. It is evidence of post-cutover fencing and replay in this fixture, with no assertion about physical fault domains, production HA, arbitrary database rollback, network timing, or performance.

[Pouria Jamali](https://github.com/pouriajamali) · [MIT license](../LICENSE)
