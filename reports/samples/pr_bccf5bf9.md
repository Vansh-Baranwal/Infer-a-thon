# Migr-Ova: ipam_ipaddress zero-downtime migration

Enforce valid IPAddress status values on ipam_ipaddress using a NOT VALID CHECK constraint followed by an online VALIDATE CONSTRAINT, and create a composite btree index on (vrf_id, status) concurrently so concurrent IP address reads and writes are never blocked.

## Verification (live, sandbox database)

| Gate | Result | Details |
|---|---|---|
| 1. Zero concurrent query failures | PASS | 0 failed of 2219 at 293 q/s, p95 2.0 ms, max 105.1 ms |
| 2. ACCESS EXCLUSIVE < 50 ms | PASS | max AE 5.0 ms (statement 5.0, sampled 0.0); lock_timeout 2000 ms; 0 lock waits, longest 0.0 ms |
| 3. No query-plan regressions | PASS | 0.12->0.10 ms (index); 0.02->0.01 ms (index) |
| 4. Data integrity | PASS | cold rows 994,469 checksum match; ipam_ipaddress_status_valid exists and i=0, valid index on (vrf_id, status)=0 |
| 5. NetBox test suite green | PASS | 238 tests: OK |

## Migration SQL (phases A-D, verified)

```sql
ALTER TABLE ipam_ipaddress ADD CONSTRAINT ipam_ipaddress_status_valid CHECK (status IN ('active', 'reserved', 'deprecated', 'dhcp', 'slaac')) NOT VALID;
CREATE INDEX CONCURRENTLY IF NOT EXISTS ipam_ipaddress_vrf_status ON ipam_ipaddress USING btree (vrf_id, status);
ALTER TABLE ipam_ipaddress VALIDATE CONSTRAINT ipam_ipaddress_status_valid;
```

## Deferred contract step (phase E, needs separate sign-off)

```sql
-- none
```

Branch: `no code changes`  Commit: `-`
