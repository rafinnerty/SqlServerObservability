"""Configurable Grafana alert rules (alerts.yml) for SQL Server Observability.

Shared by tools/render_targets.py (renders grafana/provisioning/alerting/alert-rules.yml
from alerts.yml) and by plan-bridge (the /alerts/config page reads and writes alerts.yml,
re-renders alert-rules.yml and asks Grafana to reload its alerting provisioning).

Standard library only. alerts.yml is read with the strict YAML subset parser that
targets.yml uses (plan-bridge/targets_config.py).

alerts.yml layout
  elevated_checks_enabled: false      # true once scripts/enable-elevated-checks.sql has been run
  alerts:
    <rule uid>:
      enabled: true|false
      severity: critical|warning|info
      for: 5m                         # pending period before the alert fires
      threshold: 7                    # compared with the rule's operator (gt / lt / gte)
"""
from __future__ import annotations

import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (_HERE, os.path.join(_HERE, "..", "plan-bridge")):
    if os.path.isfile(os.path.join(_candidate, "targets_config.py")) and _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import targets_config  # noqa: E402

ALERTS_FILE_NAME = "alerts.yml"
RULES_FILE_REL = "grafana/provisioning/alerting/alert-rules.yml"
SEVERITIES = ("critical", "warning", "info")
OPERATORS = ("gt", "lt", "gte", "lte")
DURATION_RE = re.compile(r"^(0|[1-9][0-9]*)(s|m|h|d)$")
FOLDER = "SQL Server Alerts"

CATEGORY_ORDER = [
    "Availability",
    "Always On",
    "Capacity & Reliability",
    "Security",
    "Daily Checks: Backups",
    "Daily Checks: Integrity",
    "Daily Checks: Database Health",
    "Daily Checks: Security",
    "Daily Checks: Instance",
    "Daily Checks: SQL Agent",
    "Query Store",
    "TempDB & Version Store",
]
GROUP_NAMES = {
    "Availability": "sql-server-availability",
    "Always On": "sql-server-availability",
    "Capacity & Reliability": "sql-server-capacity-reliability",
    "Security": "sql-server-security",
    "Daily Checks: Backups": "sql-server-daily-checks-backups",
    "Daily Checks: Integrity": "sql-server-daily-checks-integrity",
    "Daily Checks: Database Health": "sql-server-daily-checks-database-health",
    "Daily Checks: Security": "sql-server-daily-checks-security",
    "Daily Checks: Instance": "sql-server-daily-checks-instance",
    "Daily Checks: SQL Agent": "sql-server-daily-checks-agent",
    "Query Store": "sql-server-query-store",
    "TempDB & Version Store": "sql-server-tempdb",
}
GROUP_ORDER = ["sql-server-availability", "sql-server-capacity-reliability", "sql-server-security",
               "sql-server-daily-checks-backups", "sql-server-daily-checks-integrity",
               "sql-server-daily-checks-database-health", "sql-server-daily-checks-security",
               "sql-server-daily-checks-instance", "sql-server-daily-checks-agent",
               "sql-server-query-store", "sql-server-tempdb"]

ELEVATED_NOTE = "Run scripts/enable-elevated-checks.sql for cert-signed error log / DBCC DBINFO fallback"


def _rule(uid, title, category, expr, operator, threshold, unit, pending, severity, summary, description,
          enabled=True, requires_elevated=False, elevated_note="", source="built-in",
          no_data="OK", threshold_help="", runbook_url="", lookback=600):
    return {
        "uid": uid, "title": title, "category": category, "expr": expr, "operator": operator,
        "threshold": threshold, "threshold_unit": unit, "for": pending, "severity": severity,
        "summary": summary, "description": description, "enabled": enabled,
        "requires_elevated": requires_elevated, "elevated_note": elevated_note, "source": source,
        "noDataState": no_data, "threshold_help": threshold_help,
          "runbook_url": runbook_url, "lookback": lookback,
    }


_DC = "Daily Check"
_COUNT0 = "Fires when the count is above this value."

ALERT_CATALOG: list[dict] = [
    # ------------------------------------------------------------- existing 11 rules
    _rule("sqlobs-instance-down", "SQL Server instance down", "Availability",
          'min by (target) (up{target!=""})', "lt", 1, "", "1m", "critical",
          "SQL Server {{ .Labels.target }} is not answering sql_exporter",
          "sql_exporter could not connect to or query {{ .Labels.target }} (up = 0). Check the SQL Server service, network path from Docker (10.0.0.0/24) and the sql_exporter_mon login. NoData also alerts, because a stopped exporter reports nothing.",
          no_data="Alerting", threshold_help="Alerts when up is below this value (up is 1 when the scrape works)."),
    _rule("sqlobs-ag-queue-spike", "Always On send / redo queue spike", "Always On",
          'label_replace(max by (ag_name, replica, db) (mssql_ag_log_send_queue_kb), "queue", "log_send", "", "") or label_replace(max by (ag_name, replica, db) (mssql_ag_redo_queue_kb), "queue", "redo", "", "")',
          "gt", 51200, "KB", "5m", "warning",
          'AG {{ .Labels.ag_name }}: {{ .Labels.queue }} queue for {{ .Labels.db }} on {{ .Labels.replica }} is {{ printf "%.0f" .Values.A.Value }} KB',
          "The Always On {{ .Labels.queue }} queue has been above the configured threshold (51200 KB = 50 MB by default) for the pending period. A growing log send queue raises RPO (data at risk); a growing redo queue raises RTO (failover takes longer). Open the Always On tab."),
    _rule("sqlobs-ag-db-not-synchronizing", "Always On database not synchronizing / suspended", "Always On",
          "max by (ag_name, replica, db) ((mssql_ag_db_sync_state == bool 0) + mssql_ag_db_suspended)", "gt", 0, "", "2m", "critical",
          "AG {{ .Labels.ag_name }}: {{ .Labels.db }} on {{ .Labels.replica }} is NOT SYNCHRONIZING or suspended",
          "Data movement for this availability database replica is suspended or not synchronizing, so the secondary is falling behind and is not failover ready. Resume with ALTER DATABASE ... SET HADR RESUME after fixing the cause."),
    _rule("sqlobs-ag-failover-unacked", "Always On AG Failover Unacknowledged", "Always On",
          "max by (ag_name) (mssql_ag_unacknowledged_failover)", "gt", 0, "", "0s", "critical",
          "Always On AG {{ .Labels.ag_name }} failed over and nobody has acknowledged it yet",
          "The primary replica of {{ .Labels.ag_name }} moved (detected from AlwaysOn_health*.xel or live role polling by plan-bridge). Check why it failed over, that backups and Agent jobs follow the new primary, then acknowledge it at http://localhost:8080/ag-failovers to clear this alert.",
          runbook_url="http://localhost:8080/ag-failovers"),
    _rule("sqlobs-disk-space-low", "Disk space low (< 15% free)", "Capacity & Reliability",
          "min by (target, volume_mount_point) (100 * mssql_volume_available_bytes / mssql_volume_total_bytes)", "lt", 15, "% free", "10m", "warning",
          '{{ .Labels.target }} volume {{ .Labels.volume_mount_point }} has {{ printf "%.0f" .Values.A.Value }}% free',
          "An OS volume holding SQL Server database files has less free space than the configured threshold (15% by default). See the Storage tab for the 30-day forecast and largest files."),
    _rule("sqlobs-backup-overdue", "Database full backup overdue (> 7 days)", "Capacity & Reliability",
          'max by (target, db) (mssql_backup_age_hours{type="D", db!~"tempdb|model"})', "gt", 168, "hours", "15m", "warning",
          '{{ .Labels.target }}/{{ .Labels.db }}: last full backup {{ printf "%.0f" .Values.A.Value }} hours ago',
          "No full backup in msdb.dbo.backupset for longer than the configured threshold (168 hours = 7 days by default; 99999 = never backed up). On an AG secondary, backup history lives on the replica that took the backup, so judge AG databases on the primary."),
    _rule("sqlobs-suspect-pages", "Suspect pages detected", "Capacity & Reliability",
          "max by (target) (mssql_suspect_pages_total)", "gt", 0, "pages", "0s", "critical",
          '{{ .Labels.target }} has {{ printf "%.0f" .Values.A.Value }} row(s) in msdb.dbo.suspect_pages',
          "SQL Server recorded 823/824 corruption (suspect pages). Run DBCC CHECKDB on the affected database, check storage, and consider page restore or AG automatic page repair."),
    _rule("sqlobs-agent-job-failed", "SQL Agent job failed (24h)", "Capacity & Reliability",
          "max by (target) (mssql_agent_failed_jobs_24h)", "gt", 0, "jobs", "0s", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} SQL Agent job failure(s) in the last 24 hours',
          "At least one SQL Agent job outcome was Failed in the last 24 hours. See Recent Failed & Running SQL Agent Jobs on the Ops & Deadlocks tab."),
    _rule("sqlobs-deadlock-burst", "Deadlock burst (>= 3 in 10 min)", "Capacity & Reliability",
          "sum by (target) (increase(mssql_deadlocks_total[10m]))", "gt", 2.5, "deadlocks / 10 min", "0s", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} deadlocks in the last 10 minutes',
          "Deadlocks are arriving in a burst (more than the configured threshold, 2.5 by default, i.e. 3 or more). Open the Ops & Deadlocks tab and click Analyze Deadlock for the victim/survivor breakdown and root-cause hints."),
    _rule("sqlobs-long-blocking", "Long blocking (> 60 s)", "Capacity & Reliability",
          "max by (target) (mssql_max_blocking_seconds)", "gt", 60, "seconds", "2m", "warning",
          '{{ .Labels.target }}: a request has been blocked for {{ printf "%.0f" .Values.A.Value }} seconds',
          "A request has waited on a lock for longer than the configured threshold (60 seconds by default). Open the Live Activity tab to see the head blocker and the full blocking chain."),
    _rule("sqlobs-privileged-role-drift", "Sysadmin / securityadmin membership drift", "Security",
          "max by (target) (changes(mssql_sysadmin_members[1h]) + changes(mssql_securityadmin_members[1h]))", "gt", 0, "changes", "0s", "critical",
          "{{ .Labels.target }}: sysadmin or securityadmin membership changed in the last hour",
          "The number of sysadmin or securityadmin members changed. Confirm the change was approved; the Security tab lists current members and the trend.",
          lookback=3600),

    # ------------------------------------------------------------- Daily Checks: Backups
    _rule("sqlobs-diff-backup-overdue", "Differential backup overdue", "Daily Checks: Backups",
          'max by (target, db) (mssql_diff_backup_age_hours{db!~"tempdb"})', "gt", 26, "hours", "15m", "warning",
          '{{ .Labels.target }}/{{ .Labels.db }}: last differential backup {{ printf "%.0f" .Values.A.Value }} hours ago',
          "Daily Check: no differential backup (or a newer full backup) within the configured window (26 hours by default; the weekday window of Invoke-SqlEstateChecks_v2.ps1, which allows 50 hours on Sunday/Monday). 99999 = never. On an AG secondary, judge this on the primary.",
          enabled=False),
    _rule("sqlobs-log-backup-overdue", "Log backup overdue (Full / Bulk-Logged)", "Daily Checks: Backups",
          "max by (target, db) (mssql_log_backup_age_minutes)", "gt", 20, "minutes", "5m", "warning",
          '{{ .Labels.target }}/{{ .Labels.db }}: last log backup {{ printf "%.0f" .Values.A.Value }} minutes ago',
          "Daily Check: a FULL or BULK_LOGGED database has had no log backup within the configured window (20 minutes by default). 99999 = never. Databases created or switched to FULL less than one window ago are not reported.",
          enabled=False),
    _rule("sqlobs-vm-snapshot-backup", "Type 7 (VM / VSS snapshot) backup detected", "Daily Checks: Backups",
          "max by (target) (mssql_vm_snapshot_backups_8d)", "gt", 0, "backups", "0s", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} Type 7 (VM / snapshot) backup(s) in the last 8 days',
          "Daily Check: a VM / VSS snapshot backup (backupmediafamily.device_type = 7 or backupset.is_snapshot = 1) was taken in the last 8 days. Snapshot backups can leave databases without a usable CHECKDB and break the backup chain expectations; confirm they are intended.",
          enabled=False),

    # ------------------------------------------------------------- Daily Checks: Integrity
    _rule("sqlobs-checkdb-overdue", "DBCC CHECKDB overdue (> 7 days)", "Daily Checks: Integrity",
          "max by (target, db) (mssql_checkdb_age_days)", "gt", 7, "days", "1h", "warning",
          '{{ .Labels.target }}/{{ .Labels.db }}: last good DBCC CHECKDB {{ printf "%.0f" .Values.A.Value }} days ago',
          "Daily Check: the last known good DBCC CHECKDB (DATABASEPROPERTYEX LastGoodCheckDbTime, readable by sql_exporter_mon) is older than the configured threshold (7 days by default). 9999 = never checked. On an AG secondary this reflects checks recorded on the primary; use the secondary CHECKDB rule for checks run on the secondary itself.",
          enabled=True),
    _rule("sqlobs-checkdb-secondary-overdue", "DBCC CHECKDB overdue on AG secondary (> 7 days)", "Daily Checks: Integrity",
          "max by (target, db) (mssql_checkdb_secondary_age_days)", "gt", 7, "days", "1h", "warning",
          '{{ .Labels.target }}/{{ .Labels.db }} (secondary): last DBCC CHECKDB in the error log {{ printf "%.0f" .Values.A.Value }} days ago',
          "Daily Check: on this secondary replica, the error log shows no successful DBCC CHECKDB completion for the database within the configured threshold (7 days by default). Read through the certificate-signed procedure master.dbo.usp_observability_elevated_checks.",
          enabled=False, requires_elevated=True, elevated_note=ELEVATED_NOTE),

    # ------------------------------------------------------------- Daily Checks: Database Health
    _rule("sqlobs-db-not-online", "Database not ONLINE / read-only / standby", "Daily Checks: Database Health",
          "max by (target) (mssql_db_unhealthy_state_count)", "gt", 0, "databases", "5m", "critical",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} database(s) not ONLINE, read-only or in standby',
          "Daily Check: one or more databases are SUSPECT, EMERGENCY, RECOVERY_PENDING, RECOVERING, RESTORING, OFFLINE, in STANDBY or READ-ONLY (tempdb and '### TEST RESTORE ###' databases excluded). Check sys.databases.",
          enabled=True, threshold_help=_COUNT0),
    _rule("sqlobs-db-auto-shrink", "AUTO_SHRINK enabled", "Daily Checks: Database Health",
          "max by (target) (mssql_db_auto_shrink_count)", "gt", 0, "databases", "15m", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} database(s) have AUTO_SHRINK on',
          "Daily Check: AUTO_SHRINK causes fragmentation and repeated grow/shrink cycles. Turn it off (ALTER DATABASE ... SET AUTO_SHRINK OFF).",
          enabled=False, threshold_help=_COUNT0),
    _rule("sqlobs-db-page-verify-not-checksum", "PAGE_VERIFY not CHECKSUM", "Daily Checks: Database Health",
          "max by (target) (mssql_db_page_verify_not_checksum_count)", "gt", 0, "databases", "15m", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} database(s) do not use PAGE_VERIFY CHECKSUM',
          "Daily Check: databases using TORN_PAGE_DETECTION or NONE may not detect I/O corruption. Set PAGE_VERIFY CHECKSUM.",
          enabled=False, threshold_help=_COUNT0),
    _rule("sqlobs-db-trustworthy", "TRUSTWORTHY on (non-msdb)", "Daily Checks: Database Health",
          "max by (target) (mssql_db_trustworthy_count)", "gt", 0, "databases", "15m", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} database(s) other than msdb are TRUSTWORTHY',
          "Daily Check: TRUSTWORTHY ON lets db_owner code escalate to sysadmin through impersonation. Turn it off unless it is required and understood.",
          enabled=False, threshold_help=_COUNT0),
    _rule("sqlobs-db-owner-not-sa", "Database owner is not sa", "Daily Checks: Database Health",
          "max by (target) (mssql_db_owner_not_sa_count)", "gt", 0, "databases", "15m", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} database(s) are not owned by sa',
          "Daily Check: databases owned by a login other than sa (principal_id 1) can surprise you when that login is dropped or disabled. Consider ALTER AUTHORIZATION ON DATABASE::... TO [sa].",
          enabled=False, threshold_help=_COUNT0),
    _rule("sqlobs-db-compat-below-model", "Compatibility level below model", "Daily Checks: Database Health",
          "max by (target) (mssql_db_compat_below_model_count)", "gt", 0, "databases", "15m", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} database(s) are below the compatibility level of model',
          "Daily Check: a database restored or upgraded from an older version is still on a lower compatibility level than model.",
          enabled=False, threshold_help=_COUNT0),
    _rule("sqlobs-db-percent-growth", "Database file uses percent growth", "Daily Checks: Database Health",
          "max by (target) (mssql_db_percent_growth_files_count)", "gt", 0, "files", "15m", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} database file(s) use percent autogrowth',
          "Daily Check: percent autogrowth on large files grows them by ever larger amounts. Use a fixed MB growth instead.",
          enabled=False, threshold_help=_COUNT0),

    # ------------------------------------------------------------- Daily Checks: Security
    _rule("sqlobs-sa-login-enabled", "sa login enabled", "Daily Checks: Security",
          "max by (target) (mssql_sa_login_enabled)", "gt", 0, "", "15m", "critical",
          "{{ .Labels.target }}: the sa login (principal_id 1) is enabled",
          "Daily Check: the sa login is enabled. Disable it (ALTER LOGIN [sa] DISABLE) unless an application genuinely needs it.",
          enabled=False),
    _rule("sqlobs-builtin-logins", "BUILTIN Windows group logins", "Daily Checks: Security",
          "max by (target) (mssql_builtin_logins_count)", "gt", 0, "logins", "15m", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} BUILTIN* login(s)',
          "Daily Check: a BUILTIN Windows group (for example BUILTIN\\Users or BUILTIN\\Administrators) is a login, which can grant broad access.",
          enabled=False, threshold_help=_COUNT0),
    _rule("sqlobs-risky-sp-configure", "Risky sp_configure option enabled", "Daily Checks: Security",
          "max by (target) (mssql_risky_sp_configure_count)", "gt", 0, "options", "15m", "critical",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} risky sp_configure option(s) enabled',
          "Daily Check: one or more of xp_cmdshell, Ole Automation Procedures, Ad Hoc Distributed Queries, cross db ownership chaining and remote admin connections is enabled.",
          enabled=False, threshold_help=_COUNT0),
    _rule("sqlobs-startup-procedures", "Startup procedures present", "Daily Checks: Security",
          "max by (target) (mssql_startup_procedures_count)", "gt", 0, "procedures", "15m", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} startup procedure(s) in master',
          "Daily Check: a procedure in master is marked to run at startup (sp_ssis_startup excluded). Confirm it is expected.",
          enabled=False, threshold_help=_COUNT0),

    # ------------------------------------------------------------- Daily Checks: Instance
    _rule("sqlobs-unusable-cpu-cores", "Unusable CPU cores (VISIBLE OFFLINE)", "Daily Checks: Instance",
          "max by (target) (mssql_unusable_cpu_cores)", "gt", 0, "cores", "5m", "critical",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} scheduler(s) are VISIBLE OFFLINE',
          "Daily Check: SQL Server has schedulers that are VISIBLE OFFLINE, for example after a CPU was removed or affinity changed, or a licensing / configuration limit.",
          enabled=False, threshold_help=_COUNT0),
    _rule("sqlobs-recent-restart", "SQL Server restarted recently", "Daily Checks: Instance",
          "min by (target) (mssql_sql_uptime_hours)", "lt", 24, "hours uptime", "0s", "warning",
          '{{ .Labels.target }}: SQL Server started {{ printf "%.1f" .Values.A.Value }} hours ago',
          "Daily Check: SQL Server has been up for less than the configured threshold (24 hours by default). Check whether the restart was planned.",
          enabled=False, threshold_help="Alerts when uptime in hours is below this value."),

    # ------------------------------------------------------------- Daily Checks: SQL Agent
    _rule("sqlobs-agent-job-owner-not-sa", "SQL Agent job not owned by sa", "Daily Checks: SQL Agent",
          "max by (target) (mssql_agent_jobs_not_owned_by_sa_count)", "gt", 0, "jobs", "15m", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} SQL Agent job(s) are not owned by sa',
          "Daily Check: jobs owned by another login fail if that login is dropped, disabled or loses permissions.",
          enabled=False, threshold_help=_COUNT0),
    _rule("sqlobs-agent-job-long-running", "SQL Agent job running longer than threshold", "Daily Checks: SQL Agent",
          "max by (target) (mssql_agent_running_job_minutes)", "gt", 60, "minutes", "1m", "warning",
          '{{ .Labels.target }}: a SQL Agent job has been running for {{ printf "%.0f" .Values.A.Value }} minutes',
          "Running SQL Agent job has exceeded the configured duration threshold (default 60 minutes). The same threshold drives the Long-Running Jobs cards and the Long-running status in Recent Failed & Running SQL Agent Jobs: plan-bridge publishes it as mssql_agent_long_running_threshold_minutes.",
          enabled=False,
          threshold_help="A running SQL Agent job longer than this many minutes is long-running (alert, KPI cards and Agent Jobs table)."),

    # ------------------------------------------------------------- Query Store
    _rule("sqlobs-qs-plan-regression", "Query Store plan regression / flip", "Query Store",
          "max by (target, db) (mssql_qs_regressed_plans)", "gt", 0, "queries", "5m", "warning",
          '{{ .Labels.target }}/{{ .Labels.db }}: {{ printf "%.0f" .Values.A.Value }} quer(y/ies) with a flipped or regressed plan',
          "A Query Store query's dominant plan in the last 24 hours is at least 2.5x slower than its best plan over the last 14 days (minimum 5 executions and 10 ms average duration). Open the Query Store tab, compare recent_plan_id with best_plan_id in plan_visualizer_v4, and consider forcing the historical best plan.",
          enabled=True, threshold_help=_COUNT0),
    _rule("sqlobs-qs-force-plan-failed", "Query Store forced plan failed", "Query Store",
          "max by (target, db) (mssql_qs_force_plan_failed)", "gt", 0, "plans", "5m", "warning",
          '{{ .Labels.target }}/{{ .Labels.db }}: {{ printf "%.0f" .Values.A.Value }} plan(s) with force_failure_count > 0',
          "Query Store could not force a plan (force_failure_count > 0). last_force_failure_reason_desc on the Query Store tab shows why, for example an invalid plan or a schema change. Unforce or force a valid plan after reviewing the failure.",
          enabled=True, threshold_help=_COUNT0),
    _rule("sqlobs-qs-read-only", "Query Store READ_ONLY or ERROR", "Query Store",
          "max by (target, db) (mssql_qs_readonly_or_error)", "gt", 0, "", "5m", "warning",
          "{{ .Labels.target }}/{{ .Labels.db }}: Query Store is READ_ONLY or ERROR, or actual_state differs from desired_state",
          "Query Store silently flipped to READ_ONLY or ERROR, often because max_storage_size_mb was reached or the database is read-only. New queries stop being captured. Check readonly_reason and storage on the Query Store Health & Capacity table, then ALTER DATABASE ... SET QUERY_STORE (OPERATION_MODE = READ_WRITE) after freeing space if needed.",
          enabled=True, threshold_help="Fires when the value is above this (1 = Query Store READ_ONLY, ERROR, or actual_state <> desired_state)."),
    _rule("sqlobs-qs-storage-high", "Query Store storage high", "Query Store",
          "max by (target, db) (mssql_qs_storage_used_percent)", "gt", 85, "% used", "10m", "warning",
          '{{ .Labels.target }}/{{ .Labels.db }}: Query Store storage is {{ printf "%.0f" .Values.A.Value }}% used',
          "Query Store is using more of max_storage_size_mb than the configured threshold (85% by default). When it fills, Query Store switches to READ_ONLY and stops capturing. Raise MAX_STORAGE_SIZE_MB, shorten CLEANUP_POLICY, or clear old data.",
          enabled=True, threshold_help="Alerts when Query Store storage used % is above this value."),

    # ------------------------------------------------------------- TempDB & Version Store
    _rule("sqlobs-tempdb-space-high", "TempDB space high", "TempDB & Version Store",
          "max by (target) (mssql_tempdb_space_used_percent)", "gt", 85, "% used", "5m", "warning",
          '{{ .Labels.target }}: TempDB is {{ printf "%.0f" .Values.A.Value }}% allocated',
          "TempDB data files are more allocated than the configured threshold (85% by default). Open the DBs & Storage tab, check user objects, internal objects and the version store, and look for sessions holding TempDB space. Add or grow equally sized TempDB data files if the instance is genuinely out of room.",
          enabled=True, threshold_help="Alerts when TempDB allocated % is above this value."),
    _rule("sqlobs-tempdb-version-store-high", "TempDB version store high", "TempDB & Version Store",
          "max by (target) (mssql_tempdb_version_store_mb)", "gt", 2048, "MB", "10m", "warning",
          '{{ .Labels.target }}: TempDB version store is {{ printf "%.0f" .Values.A.Value }} MB',
          "The TempDB version store is larger than the configured threshold (2048 MB by default). Long-running RCSI, snapshot or Always On readable-secondary transactions pin old row versions. Open Active Version Store Transactions on the DBs & Storage tab.",
          enabled=True, threshold_help="Alerts when the TempDB version store is above this many MB."),
    _rule("sqlobs-tempdb-version-store-long-txn", "TempDB version store long transaction", "TempDB & Version Store",
          "max by (target) (mssql_tempdb_longest_version_store_txn_seconds)", "gt", 1800, "seconds", "5m", "warning",
          '{{ .Labels.target }}: a snapshot / RCSI transaction has been open for {{ printf "%.0f" .Values.A.Value }} seconds',
          "An active snapshot or RCSI transaction has been pinning the version store longer than the configured threshold (1800 seconds = 30 minutes by default). Forgotten transactions, long reports on a readable secondary, and uncommitted snapshot sessions are the usual causes. See Active Version Store Transactions on the DBs & Storage tab.",
          enabled=True, threshold_help="Alerts when the oldest version-store transaction is older than this many seconds."),
    _rule("sqlobs-tempdb-allocation-contention", "TempDB allocation contention", "TempDB & Version Store",
          "max by (target) (mssql_tempdb_allocation_contention_waits)", "gt", 5, "waiters", "2m", "warning",
          '{{ .Labels.target }}: {{ printf "%.0f" .Values.A.Value }} task(s) waiting on TempDB PFS/GAM/SGAM page latches',
          "More tasks than the configured threshold (5 by default) are waiting on PAGELATCH_* for TempDB PFS, GAM or SGAM pages (resource 2:*:*). Add equally sized TempDB data files (one per logical CPU up to 8), keep autogrowth identical, and check the allocation-contention panels on the DBs & Storage tab.",
          enabled=True, threshold_help="Alerts when the number of TempDB PFS/GAM/SGAM waiters is above this value."),
]

CATALOG_BY_UID = {r["uid"]: r for r in ALERT_CATALOG}
EDITABLE_KEYS = ("enabled", "severity", "for", "threshold")


class AlertsConfigError(ValueError):
    """alerts.yml (or a posted configuration) is invalid; the message says why."""


def _num(value, where: str):
    if isinstance(value, bool) or value is None:
        raise AlertsConfigError(f"{where}: expected a number")
    if isinstance(value, (int, float)):
        n = value
    else:
        try:
            n = float(str(value).strip())
        except ValueError:
            raise AlertsConfigError(f"{where}: expected a number, got {value!r}")
    if n != n or n in (float("inf"), float("-inf")):
        raise AlertsConfigError(f"{where}: expected a finite number")
    if isinstance(n, float) and n.is_integer() and abs(n) < 1e15:
        return int(n)
    return n


def _bool(value, where: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false", "yes", "no", "on", "off", "1", "0"):
        return value.strip().lower() in ("true", "yes", "on", "1")
    raise AlertsConfigError(f"{where}: expected true or false")


def default_config() -> dict:
    return {
        "elevated_checks_enabled": False,
        "alerts": {r["uid"]: {"enabled": r["enabled"], "severity": r["severity"], "for": r["for"],
                              "threshold": r["threshold"]} for r in ALERT_CATALOG},
    }


def normalise_config(doc, base: dict | None = None) -> dict:
    """Validate a parsed alerts.yml (or posted JSON) and merge it over defaults (or base)."""
    cfg = default_config()
    if base:
        cfg["elevated_checks_enabled"] = bool(base.get("elevated_checks_enabled", False))
        for uid, vals in (base.get("alerts") or {}).items():
            if uid in cfg["alerts"]:
                cfg["alerts"][uid].update({k: vals[k] for k in EDITABLE_KEYS if k in vals})
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        raise AlertsConfigError("alerts.yml: expected a mapping with 'alerts:'")
    for key in doc:
        if key not in ("elevated_checks_enabled", "alerts"):
            raise AlertsConfigError(f"alerts.yml: unknown top-level key {key!r}")
    if "elevated_checks_enabled" in doc and doc["elevated_checks_enabled"] is not None:
        cfg["elevated_checks_enabled"] = _bool(doc["elevated_checks_enabled"], "elevated_checks_enabled")
    alerts = doc.get("alerts")
    if alerts is None:
        alerts = {}
    if not isinstance(alerts, dict):
        raise AlertsConfigError("alerts.yml: 'alerts' must be a mapping keyed by rule uid")
    for uid, vals in alerts.items():
        if uid not in CATALOG_BY_UID:
            raise AlertsConfigError(f"alerts.yml: unknown alert uid {uid!r}")
        if vals is None:
            continue
        if not isinstance(vals, dict):
            raise AlertsConfigError(f"alerts.yml: {uid} must be a mapping")
        target = cfg["alerts"][uid]
        for key, value in vals.items():
            if key not in EDITABLE_KEYS:
                raise AlertsConfigError(f"alerts.yml: {uid}: unknown key {key!r} (allowed: enabled, severity, for, threshold)")
            if value is None:
                continue
            where = f"{uid}.{key}"
            if key == "enabled":
                target[key] = _bool(value, where)
            elif key == "severity":
                sev = str(value).strip().lower()
                if sev not in SEVERITIES:
                    raise AlertsConfigError(f"{where}: severity must be one of {', '.join(SEVERITIES)}")
                target[key] = sev
            elif key == "for":
                dur = str(value).strip()
                if not DURATION_RE.match(dur):
                    raise AlertsConfigError(f"{where}: 'for' must be a duration like 0s, 30s, 5m, 1h or 1d")
                target[key] = dur
            elif key == "threshold":
                n = _num(value, where)
                if n < 0:
                    raise AlertsConfigError(f"{where}: threshold must be 0 or more")
                target[key] = n
    for uid, vals in cfg["alerts"].items():
        if vals["enabled"] and CATALOG_BY_UID[uid]["requires_elevated"] and not cfg["elevated_checks_enabled"]:
            raise AlertsConfigError(
                f"{uid} needs the certificate-signed elevated checks: run scripts/enable-elevated-checks.sql, "
                "then set elevated_checks_enabled: true")
    return cfg


def parse_alerts_config(text: str) -> dict:
    try:
        doc = targets_config.parse_yaml_subset(text)
    except targets_config.TargetsError as exc:
        raise AlertsConfigError(f"alerts.yml: {exc}")
    return normalise_config(doc)


def load_alerts_config(path: str) -> dict:
    """Load alerts.yml merged with catalogue defaults. A missing file means all defaults."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            text = fh.read()
    except FileNotFoundError:
        return default_config()
    return parse_alerts_config(text)


def fmt_num(n) -> str:
    if isinstance(n, float):
        if n.is_integer():
            return str(int(n))
        return repr(n)
    return str(n)


def _yaml_comment(text: str) -> str:
    return " ".join(str(text).split())


def dump_alerts_yaml(config: dict) -> str:
    cfg = normalise_config(config)
    out = [
        "# alerts.yml - which Grafana alert rules are enabled, and their thresholds.\n",
        "# Maintained by the Alert Config page (http://localhost:8080/alerts/config) or edited by hand.\n",
        "# After a manual edit run:  python tools/render_targets.py   (then Grafana reloads the file,\n",
        "# or run: docker compose restart grafana)\n",
        "#\n",
        "# Each rule accepts: enabled (true/false), severity (critical|warning|info),\n",
        "#   for (pending period: 0s, 30s, 5m, 1h, 1d) and threshold (a number >= 0).\n",
        "# Rules missing from this file use the defaults from tools/alerts_config.py.\n",
        "\n",
        "# Certificate-signed catch-all for checks that need more than the least-privilege\n",
        "# sql_exporter_mon login (scripts/enable-elevated-checks.sql). Leave false until it has been run.\n",
        "elevated_checks_enabled: " + ("true" if cfg["elevated_checks_enabled"] else "false") + "\n",
        "\n",
        "alerts:\n",
    ]
    category = None
    for r in ALERT_CATALOG:
        if r["category"] != category:
            category = r["category"]
            out.append(f"\n  # ---- {category} " + "-" * max(3, 70 - len(category)) + "\n")
        v = cfg["alerts"][r["uid"]]
        unit = f" ({r['threshold_unit']})" if r["threshold_unit"] else ""
        op = {"gt": ">", "lt": "<", "gte": ">=", "lte": "<="}[r["operator"]]
        note = f" [cert-signed opt-in: {r['elevated_note']}]" if r["requires_elevated"] else ""
        out.append(f"  # {r['title']}: alerts when value {op} threshold{unit}{note}\n")
        out.append(f"  {r['uid']}:\n")
        out.append(f"    enabled: {'true' if v['enabled'] else 'false'}\n")
        out.append(f"    severity: {v['severity']}\n")
        out.append(f"    for: {v['for']}\n")
        out.append(f"    threshold: {fmt_num(v['threshold'])}\n")
    return "".join(out)


def _q(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _render_rule(r: dict, v: dict) -> list[str]:
    return [
        f"      - uid: {r['uid']}\n",
        f"        title: {_q(r['title'])}\n",
        "        condition: C\n",
        "        data:\n",
        "          - refId: A\n",
        "            relativeTimeRange:\n",
        f"              from: {r['lookback']}\n",
        "              to: 0\n",
        "            datasourceUid: prometheus\n",
        "            model:\n",
        "              refId: A\n",
        "              datasource:\n",
        "                type: prometheus\n",
        "                uid: prometheus\n",
        "              editorMode: code\n",
        f"              expr: {_q(r['expr'])}\n",
        "              instant: true\n",
        "              range: false\n",
        "              intervalMs: 15000\n",
        "              maxDataPoints: 43200\n",
        '              legendFormat: ""\n',
        "          - refId: C\n",
        "            relativeTimeRange:\n",
        "              from: 0\n",
        "              to: 0\n",
        "            datasourceUid: __expr__\n",
        "            model:\n",
        "              refId: C\n",
        "              type: threshold\n",
        "              expression: A\n",
        "              datasource:\n",
        "                type: __expr__\n",
        "                uid: __expr__\n",
        "              conditions:\n",
        "                - evaluator:\n",
        f"                    type: {r['operator']}\n",
        f"                    params: [{fmt_num(v['threshold'])}]\n",
        f"        noDataState: {r['noDataState']}\n",
        "        execErrState: Error\n",
        f"        for: {v['for']}\n",
        "        isPaused: false\n",
        "        labels:\n",
        f"          severity: {v['severity']}\n",
        "          stack: sql-observability\n",
        "        annotations:\n",
        f"          summary: {_q(r['summary'])}\n",
        f"          description: {_q(r['description'])}\n",
    ] + ([f"          runbook_url: {_q(r['runbook_url'])}\n"] if r.get("runbook_url") else [])


def render_alert_rules_yml(config: dict) -> str:
    cfg = normalise_config(config)
    out = [
        "# GENERATED by tools/render_targets.py and plan-bridge (/alerts/config) from alerts.yml - do not edit by hand.\n",
        "# Grafana Unified Alerting rules for the SQL Server observability stack.\n",
        "# Loaded automatically at startup from /etc/grafana/provisioning/alerting.\n",
        "#\n",
        "# Every rule is: A = Prometheus instant query (sql_exporter metrics), C = threshold on A.\n",
        "# Templates use .Labels / .Values instead of $labels / $values because Grafana\n",
        "# expands $VARIABLES from the environment in provisioning files.\n",
        "# Provisioned rules are read-only in the UI. Enable, disable or tune rules in alerts.yml\n",
        "# or on the Alert Config page (http://localhost:8080/alerts/config). Only enabled rules are written here.\n",
        "apiVersion: 1\n",
        "\n",
        "groups:\n",
    ]
    groups: dict[str, list[str]] = {g: [] for g in GROUP_ORDER}
    enabled_count = 0
    rendered_uids: set[str] = set()
    for r in ALERT_CATALOG:
        v = cfg["alerts"][r["uid"]]
        if not v["enabled"]:
            continue
        if r["requires_elevated"] and not cfg["elevated_checks_enabled"]:
            continue
        enabled_count += 1
        rendered_uids.add(r["uid"])
        groups[GROUP_NAMES[r["category"]]].extend(_render_rule(r, v))
    if enabled_count == 0:
        # Grafana rejects a group with no rules; keep one empty group so the file stays valid.
        out += [
            "  - orgId: 1\n",
            "    name: sql-server-availability\n",
            f"    folder: {FOLDER}\n",
            "    interval: 1m\n",
            "    rules: []\n",
        ]
    for g in GROUP_ORDER:
        if not groups[g]:
            continue
        out += [
            "  - orgId: 1\n",
            f"    name: {g}\n",
            f"    folder: {FOLDER}\n",
            "    interval: 1m\n",
            "    rules:\n",
        ]
        out += groups[g]
    out += _delete_rules(rendered_uids)
    return "".join(out)


def _delete_rules(rendered_uids: set[str]) -> list[str]:
    """Grafana keeps provisioned rules that disappear from the file, so every disabled
    rule is listed under deleteRules. Grafana ignores uids that do not exist."""
    disabled = [r["uid"] for r in ALERT_CATALOG if r["uid"] not in rendered_uids]
    if not disabled:
        return []
    out = ["\ndeleteRules:\n"]
    for uid in disabled:
        out.append("  - orgId: 1\n")
        out.append(f"    uid: {uid}\n")
    return out


def public_catalog(config: dict) -> dict:
    """Catalogue + current settings, for GET /api/alerts/config and the UI."""
    cfg = normalise_config(config)
    rules = []
    for r in ALERT_CATALOG:
        v = cfg["alerts"][r["uid"]]
        rules.append({
            "uid": r["uid"], "title": r["title"], "category": r["category"], "operator": r["operator"],
            "threshold_unit": r["threshold_unit"], "threshold_help": r["threshold_help"],
            "description": r["description"], "requires_elevated": r["requires_elevated"],
            "elevated_note": r["elevated_note"], "default_enabled": r["enabled"],
            "enabled": v["enabled"], "severity": v["severity"], "for": v["for"], "threshold": v["threshold"],
        })
    return {"elevated_checks_enabled": cfg["elevated_checks_enabled"], "categories": CATEGORY_ORDER,
            "severities": list(SEVERITIES), "rules": rules}


def atomic_write(path: str, content: str) -> None:
    """Write in place: alerts.yml and alert-rules.yml are bind-mounted as single files
    into plan-bridge, so replacing them by rename would detach the mount."""
    with open(path, "r+", encoding="utf-8", newline="\n") as fh:
        fh.seek(0)
        fh.write(content)
        fh.truncate()
