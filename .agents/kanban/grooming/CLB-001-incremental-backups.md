### Incremental backups for databases and files

Stage: grooming

**Criticality:** Low

**TAGS:** feature, backup, database

**Description:**
Database and file backups default to one full backup per day. Incremental backups are deferred until needed,
particularly for large databases and limited storage capacity.

**Problem:**
Only full backups are available today.

**Impact:**
Large databases and limited storage capacity are where daily full backups are expected to become a constraint.

**Recommendation:**
Keep the work deferred until needed. Before implementation, settle the open questions below in an approved design.
Preserve file ownership, permissions and symbolic links when file recovery requires them.

**Acceptance Criteria:**
- An approved design covers backup, recovery, retention, operational monitoring and migration from existing full backups.
- A recovery drill proves a full backup plus increments restores the expected data, including failure handling for missing or corrupt increments.
- Daily full backups remain the default until explicitly configured otherwise.

**Open questions:**
- Which database engines and file sources are supported, and what are the consistency guarantees, full-backup cadence and incremental chain format?
- What are the recovery point objectives, retention, storage sizing, integrity verification and behavior when a chain is incomplete?
