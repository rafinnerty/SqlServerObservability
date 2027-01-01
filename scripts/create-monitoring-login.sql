/*
    create-monitoring-login.sql
    Least-privilege SQL login for burningalchemist/sql_exporter, the Grafana
    Microsoft SQL Server datasources and plan-bridge.

    Run on EACH instance (sql1 and sql2) in SSMS or sqlcmd, connected as sysadmin.
    Safe to re-run: every step checks whether the object or permission already exists.
    Re-run it after adding this version so the Query Store dashboards can read
    every database (see step 4) and the Ops, Security & Deadlocks dashboard can
    read SQL Agent job history, backup history and suspect pages in msdb (step 5).

    Before running:
      1. Replace CHANGE_ME_STRONG_PASSWORD with the same password you put in
         SQL_EXPORTER_PASSWORD in the stack's .env file. If the login already
         exists, its password is left unchanged, so leave the placeholder as is.
      2. SQL authentication must be enabled (mixed mode). Check with:
             SELECT SERVERPROPERTY('IsIntegratedSecurityOnly') AS windows_auth_only;
         1 = Windows authentication only. To enable mixed mode: in SSMS right-click
         the server > Properties > Security > "SQL Server and Windows Authentication
         mode", then restart the SQL Server service. Or with T-SQL (needs a restart):
             EXEC sys.sp_configure N'show advanced options', 1; RECONFIGURE;
             -- LoginMode 2 = mixed mode
             EXEC xp_instance_regwrite N'HKEY_LOCAL_MACHINE',
                  N'Software\Microsoft\MSSQLServer\MSSQLServer',
                  N'LoginMode', REG_DWORD, 2;
*/

USE [master];
GO

SET NOCOUNT ON;

DECLARE @login sysname = N'sql_exporter_mon';

-- 1. Server login
IF NOT EXISTS (SELECT 1 FROM sys.server_principals WHERE name = @login)
BEGIN
    CREATE LOGIN [sql_exporter_mon]
        WITH PASSWORD = N'CHANGE_ME_STRONG_PASSWORD',
             DEFAULT_DATABASE = [master],
             CHECK_POLICY = ON,
             CHECK_EXPIRATION = OFF;
    PRINT 'Created login sql_exporter_mon.';
END
ELSE
    PRINT 'Login sql_exporter_mon already exists (password left unchanged).';

-- 2. Database user in master
IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = @login)
BEGIN
    CREATE USER [sql_exporter_mon] FOR LOGIN [sql_exporter_mon] WITH DEFAULT_SCHEMA = [dbo];
    PRINT 'Created user sql_exporter_mon in master.';
END
ELSE
    PRINT 'User sql_exporter_mon already exists in master.';

-- 3. Least-privilege server permissions
--    CONNECT SQL is granted to the public role by default; granted explicitly anyway.
--    VIEW SERVER STATE: read the DMVs used by the collectors. On SQL Server 2022+
--        it also covers VIEW SERVER PERFORMANCE STATE.
--    VIEW ANY DEFINITION: see all databases/files in sys.master_files and AG metadata.
--    CONNECT ANY DATABASE (SQL Server 2014+): lets the login connect to every
--        database, including ones created later, without a user in each database.
--        It grants no permission inside a database beyond connecting. Combined with
--        VIEW SERVER STATE this is the documented way for a monitoring login to read
--        database state in every database, and it works on AG secondary replicas,
--        where user databases are read-only and CREATE USER is not allowed.
GRANT CONNECT SQL TO [sql_exporter_mon];
GRANT VIEW SERVER STATE TO [sql_exporter_mon];
GRANT VIEW ANY DEFINITION TO [sql_exporter_mon];
GRANT CONNECT ANY DATABASE TO [sql_exporter_mon];
GO

-- 4. Query Store in user databases
--    sys.query_store_* needs VIEW DATABASE STATE (SQL Server 2016-2019) or
--    VIEW DATABASE PERFORMANCE STATE (SQL Server 2022+). VIEW SERVER STATE covers
--    the server-level performance permission, and CONNECT ANY DATABASE lets the
--    login enter each database, so on SQL Server 2022/2025 step 3 is normally enough.
--    The loop below also creates the user and grants VIEW DATABASE STATE in every
--    online database that is writable on this instance, which covers older versions
--    and makes the access explicit. Read-only databases (AG secondaries, snapshots)
--    are skipped: their users and permissions come from the primary through the AG,
--    and CONNECT ANY DATABASE covers them in the meantime.
DECLARE @sql nvarchar(max) = N'';

SELECT @sql += N'
USE ' + QUOTENAME(d.name) + N';
IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N''sql_exporter_mon'')
BEGIN
    CREATE USER [sql_exporter_mon] FOR LOGIN [sql_exporter_mon] WITH DEFAULT_SCHEMA = [dbo];
    PRINT ''Created user sql_exporter_mon in ' + REPLACE(d.name, '''', '''''') + N'.'';
END;
GRANT VIEW DATABASE STATE TO [sql_exporter_mon];
'
FROM sys.databases AS d
WHERE d.database_id > 4                 -- skip master, tempdb, model, msdb (handled separately / not needed)
  AND d.state = 0                       -- ONLINE
  AND d.is_read_only = 0
  AND d.user_access_desc = N'MULTI_USER'
  AND DATABASEPROPERTYEX(d.name, 'Updateability') = N'READ_WRITE';

-- tempdb is recreated at every restart, so a user there would not survive.
-- CONNECT ANY DATABASE (step 3) lets sql_exporter_mon enter tempdb on every
-- start. VIEW SERVER STATE covers tempdb.sys.dm_db_file_space_usage,
-- dm_db_session_space_usage, dm_db_task_space_usage, sys.dm_os_waiting_tasks
-- and sys.dm_tran_active_snapshot_database_transactions (VIEW SERVER PERFORMANCE
-- STATE on SQL Server 2022+ is included in VIEW SERVER STATE). No extra tempdb
-- grant is required, and none would persist across a restart. Every login can
-- already connect to tempdb even without CONNECT ANY DATABASE.

IF @sql <> N''
    EXEC sys.sp_executesql @sql;
ELSE
    PRINT 'No writable online user databases found for per-database grants.';
GO

-- 5. msdb: SQL Agent jobs, backup history and suspect pages
--    msdb is skipped by the loop in step 4. These objects are not covered by
--    VIEW SERVER STATE, so the monitoring user is created in msdb and given
--    read-only access:
--      SQLAgentReaderRole       built-in read-only Agent role (no job changes)
--      SELECT dbo.sysjobs, dbo.sysjobhistory, dbo.sysjobactivity, dbo.syssessions
--                               the Agent base tables read by the collectors and the
--                               Ops dashboard (SQLAgentReaderRole only grants the
--                               msdb procedures/views, not SELECT on these tables)
--      SELECT dbo.backupset     last full / differential / log backup per database
--      SELECT dbo.suspect_pages pages SQL Server has marked suspect (823/824/825)
--
--    Failed logins and important error log entries are NOT read with
--    xp_readerrorlog, because that procedure needs sysadmin (or securityadmin).
--    They are read instead from the built-in system_health Extended Events
--    session (sys.fn_xe_file_target_read_file, sys.dm_xe_session_targets) and
--    from sys.dm_os_ring_buffers (RING_BUFFER_SECURITY_ERROR), which only need
--    VIEW SERVER STATE granted in step 3. No sysadmin or securityadmin is granted.
USE [msdb];

IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N'sql_exporter_mon')
BEGIN
    CREATE USER [sql_exporter_mon] FOR LOGIN [sql_exporter_mon] WITH DEFAULT_SCHEMA = [dbo];
    PRINT 'Created user sql_exporter_mon in msdb.';
END
ELSE
    PRINT 'User sql_exporter_mon already exists in msdb.';

IF NOT EXISTS (
    SELECT 1
    FROM sys.database_role_members AS rm
    INNER JOIN sys.database_principals AS r ON r.principal_id = rm.role_principal_id
    INNER JOIN sys.database_principals AS m ON m.principal_id = rm.member_principal_id
    WHERE r.name = N'SQLAgentReaderRole'
      AND m.name = N'sql_exporter_mon'
)
BEGIN
    ALTER ROLE [SQLAgentReaderRole] ADD MEMBER [sql_exporter_mon];
    PRINT 'Added sql_exporter_mon to SQLAgentReaderRole in msdb.';
END
ELSE
    PRINT 'sql_exporter_mon is already a member of SQLAgentReaderRole.';

GRANT SELECT ON dbo.backupset TO [sql_exporter_mon];
GRANT SELECT ON dbo.suspect_pages TO [sql_exporter_mon];
GRANT SELECT ON dbo.sysjobs TO [sql_exporter_mon];
GRANT SELECT ON dbo.sysjobhistory TO [sql_exporter_mon];
GRANT SELECT ON dbo.sysjobactivity TO [sql_exporter_mon];
GRANT SELECT ON dbo.syssessions TO [sql_exporter_mon];
GO

USE [master];
GO

-- 6. Verify
SELECT p.name,
       p.type_desc,
       p.is_disabled,
       sp.permission_name,
       sp.state_desc
FROM sys.server_principals AS p
LEFT JOIN sys.server_permissions AS sp
       ON sp.grantee_principal_id = p.principal_id
WHERE p.name = N'sql_exporter_mon'
ORDER BY sp.permission_name;
GO

-- msdb access check
USE [msdb];
SELECT dp.name,
       dp.type_desc,
       COALESCE(r.name, N'') AS role_name,
       perm.permission_name,
       OBJECT_SCHEMA_NAME(perm.major_id) + N'.' + OBJECT_NAME(perm.major_id) AS object_name,
       perm.state_desc
FROM sys.database_principals AS dp
LEFT JOIN sys.database_role_members AS rm ON rm.member_principal_id = dp.principal_id
LEFT JOIN sys.database_principals AS r ON r.principal_id = rm.role_principal_id
LEFT JOIN sys.database_permissions AS perm
       ON perm.grantee_principal_id = dp.principal_id
      AND perm.class = 1
WHERE dp.name = N'sql_exporter_mon';
GO

-- tempdb access check. Runs as sql_exporter_mon so a missing VIEW SERVER STATE
-- or CONNECT ANY DATABASE grant fails here instead of at the first scrape.
-- Safe to re-run: read-only DMV probes, no objects created in tempdb.
EXECUTE AS LOGIN = N'sql_exporter_mon';
SELECT
    HAS_PERMS_BY_NAME(NULL, NULL, 'VIEW SERVER STATE')     AS view_server_state,
    HAS_PERMS_BY_NAME(NULL, NULL, 'CONNECT ANY DATABASE')  AS connect_any_database,
    (SELECT COUNT(*) FROM tempdb.sys.dm_db_file_space_usage) AS tempdb_file_space_rows,
    (SELECT COUNT(*) FROM sys.dm_tran_active_snapshot_database_transactions) AS snapshot_txn_rows,
    (SELECT COUNT(*) FROM sys.dm_os_waiting_tasks WHERE resource_description LIKE N'2:%') AS tempdb_wait_rows;
REVERT;
GO
-- 7. Lightweight Extended Events session for failed logins (18456/18452) and critical errors (Sev 17+, 823/824/825, 9002, 1105, 701, 1205)
--    Captures SQL Auth failed logins (Sev 14) which system_health and RING_BUFFER_SECURITY_ERROR do not record,
--    while keeping sql_exporter_mon strictly least-privilege (readable via VIEW SERVER STATE, no sysadmin/xp_readerrorlog).
USE [master];
GO
IF NOT EXISTS (SELECT 1 FROM sys.server_event_sessions WHERE name = N'dba_observability_audit')
BEGIN
    CREATE EVENT SESSION [dba_observability_audit] ON SERVER
    ADD EVENT sqlserver.error_reported (
        ACTION (
            sqlserver.client_app_name,
            sqlserver.client_hostname,
            sqlserver.database_name,
            sqlserver.session_id,
            sqlserver.username
        )
        WHERE (
            error_number = 18456    -- Login failed
            OR error_number = 18452 -- Untrusted domain login
            OR error_number = 823   -- Operating system I/O error
            OR error_number = 824   -- Logical consistency I/O error
            OR error_number = 825   -- Read-retry warning
            OR error_number = 9002  -- Transaction log full
            OR error_number = 1105  -- Filegroup full
            OR error_number = 701   -- Out of memory
            OR error_number = 1205  -- Deadlock victim
            OR error_number = 17803 -- Memory allocation failure
            OR severity >= 17
        )
    )
    ADD TARGET package0.ring_buffer (SET max_memory = 4096, max_events_limit = 500)
    WITH (STARTUP_STATE = ON);
    PRINT 'Created Extended Events session dba_observability_audit.';
END
ELSE
    PRINT 'Extended Events session dba_observability_audit already exists.';
GO
IF NOT EXISTS (SELECT 1 FROM sys.dm_xe_sessions WHERE name = N'dba_observability_audit')
BEGIN
    ALTER EVENT SESSION [dba_observability_audit] ON SERVER STATE = START;
    PRINT 'Started Extended Events session dba_observability_audit.';
END
ELSE
    PRINT 'Extended Events session dba_observability_audit is already running.';
GO
