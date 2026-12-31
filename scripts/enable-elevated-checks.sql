-- enable-elevated-checks.sql
-- Optional, opt-in catch-all for Daily Checks that need more than the least-privilege
-- sql_exporter_mon login. Run it once per instance as sysadmin (sqlcmd -i or SSMS).
--
-- What it creates (all in master):
--   certificate  [cert_sqlobs_elevated_checks]
--   login        [sqlobs_elevated_cert_login]  FROM CERTIFICATE, granted sysadmin.
--                A certificate-mapped login has no password and cannot be used to log in;
--                its permissions only apply inside modules signed by this certificate.
--   procedure    master.dbo.usp_observability_elevated_checks @CheckName sysname
--                read-only; signed with the certificate (ADD SIGNATURE).
--   grant        EXECUTE on that procedure to [sql_exporter_mon], and nothing else.
--
-- sql_exporter_mon never becomes sysadmin. If anyone alters the procedure body,
-- SQL Server drops the signature automatically and the elevated calls fail until the
-- procedure is signed again (re-run this script).
--
-- Supported @CheckName values:
--   'checkdb_errorlog'  last "DBCC CHECKDB (...) ... found 0 errors" completion per database
--                       from this instance's error log (xp_readerrorlog). Use it for AG
--                       secondary replicas, where CHECKDB does not update LastGoodCheckDbTime.
--   'checkdb_secondary_metric' returns the final db and age_days metric for local
--                              AG secondary databases directly to the collector.
--   'checkdb_dbinfo'    dbi_dbccLastKnownGood from DBCC DBINFO WITH TABLERESULTS, for builds
--                       older than SQL Server 2016 SP2 / 2017 CU9 that lack
--                       DATABASEPROPERTYEX(name, 'LastGoodCheckDbTime').
--
-- After running it, set elevated_checks_enabled: true in alerts.yml (or tick
-- "Elevated checks installed" on http://localhost:8080/alerts/config) and enable the
-- rules that need it.
--
-- Idempotent: safe to run again. Each run drops and recreates the procedure,
-- certificate-mapped login and certificate, then signs the procedure again.
-- If you installed an earlier version, run this script again before using the
-- updated collector. A teardown block is at the bottom (commented out).

USE [master];
GO

SET NOCOUNT ON;
GO

-- 0. Remove any previous installation.
-- The private key is removed after signing, so an existing certificate cannot
-- sign the updated procedure. Recreate the procedure, login and certificate.
-- Refuse to remove a login with the same name that belongs to something else.
IF EXISTS (
    SELECT 1
    FROM sys.server_principals AS sp
    WHERE sp.name = N'sqlobs_elevated_cert_login'
      AND (sp.type <> 'C'
           OR NOT EXISTS (
               SELECT 1 FROM sys.certificates AS c
               WHERE c.name = N'cert_sqlobs_elevated_checks'
                 AND c.sid = sp.sid))
)
    THROW 50000, N'Login sqlobs_elevated_cert_login exists but is not mapped to cert_sqlobs_elevated_checks. Review it before reinstalling.', 1;

IF EXISTS (
    SELECT 1
    FROM sys.crypt_properties AS cp
    JOIN sys.certificates AS c ON c.thumbprint = cp.thumbprint
    WHERE c.name = N'cert_sqlobs_elevated_checks'
      AND cp.major_id <> ISNULL(OBJECT_ID(N'dbo.usp_observability_elevated_checks', N'P'), -1)
)
    THROW 50001, N'cert_sqlobs_elevated_checks signs other objects. Review them before reinstalling.', 1;

DROP PROCEDURE IF EXISTS dbo.usp_observability_elevated_checks;
IF EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'sqlobs_elevated_cert_login')
    DROP LOGIN [sqlobs_elevated_cert_login];
IF EXISTS (SELECT 1 FROM sys.certificates WHERE name = N'cert_sqlobs_elevated_checks')
    DROP CERTIFICATE [cert_sqlobs_elevated_checks];
GO

-- 1. Certificate
IF NOT EXISTS (SELECT 1 FROM sys.certificates WHERE name = N'cert_sqlobs_elevated_checks')
BEGIN
    CREATE CERTIFICATE [cert_sqlobs_elevated_checks]
        ENCRYPTION BY PASSWORD = N'SqlObs-elevated-checks-cert-2026!'
        WITH SUBJECT = N'SQL Server Observability: certificate-signed elevated Daily Checks',
             EXPIRY_DATE = N'20991231';
    PRINT 'Created certificate cert_sqlobs_elevated_checks.';
END
ELSE
    PRINT 'Certificate cert_sqlobs_elevated_checks already exists.';
GO

-- 2. Certificate-mapped login (cannot log in) with the privilege the checks need.
IF NOT EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'sqlobs_elevated_cert_login')
BEGIN
    CREATE LOGIN [sqlobs_elevated_cert_login] FROM CERTIFICATE [cert_sqlobs_elevated_checks];
    PRINT 'Created login sqlobs_elevated_cert_login from certificate.';
END
ELSE
    PRINT 'Login sqlobs_elevated_cert_login already exists.';
GO

IF NOT EXISTS (
    SELECT 1
    FROM sys.server_role_members AS rm
    JOIN sys.server_principals AS r ON r.principal_id = rm.role_principal_id
    JOIN sys.server_principals AS m ON m.principal_id = rm.member_principal_id
    WHERE r.name = N'sysadmin' AND m.name = N'sqlobs_elevated_cert_login')
BEGIN
    ALTER SERVER ROLE [sysadmin] ADD MEMBER [sqlobs_elevated_cert_login];
    PRINT 'Added sqlobs_elevated_cert_login to sysadmin (only usable through signed modules).';
END
GO

-- The private key is only needed to sign. Remove it so nobody can sign other modules
-- with this certificate later. (Signing again means re-creating the certificate.)
IF EXISTS (SELECT 1 FROM sys.certificates
           WHERE name = N'cert_sqlobs_elevated_checks' AND pvt_key_encryption_type <> N'NO')
BEGIN
    -- Keep the key until the procedure below is signed; removed after signing.
    PRINT 'Private key present; it will be removed after signing.';
END
GO

-- 3. Read-only catch-all procedure
CREATE OR ALTER PROCEDURE dbo.usp_observability_elevated_checks
    @CheckName sysname
WITH EXECUTE AS OWNER
AS
BEGIN
    SET NOCOUNT ON;

    IF @CheckName IN (N'checkdb_errorlog', N'checkdb_secondary_metric')
    BEGIN
        DECLARE @log TABLE (
            LogDate datetime NULL,
            ProcessInfo nvarchar(100) NULL,
            Text nvarchar(max) NULL
        );
        -- Archive 0 = current error log. Parameter 3 filters the text.
        INSERT INTO @log (LogDate, ProcessInfo, Text)
        EXEC sys.xp_readerrorlog 0, 1, N'DBCC CHECKDB', N'found 0 errors';

        IF @CheckName = N'checkdb_secondary_metric'
        BEGIN
            ;WITH found AS (
                SELECT d.name AS db, MAX(l.LogDate) AS last_checkdb
                FROM sys.databases AS d
                LEFT JOIN @log AS l
                       ON l.Text LIKE N'DBCC CHECKDB (' + REPLACE(REPLACE(REPLACE(d.name, N'[', N'[[]'), N'%', N'[%]'), N'_', N'[_]') + N') %'
                GROUP BY d.name
            )
            SELECT
                CAST(d.name AS sysname) AS db,
                CAST(CASE
                  WHEN f.last_checkdb IS NULL THEN 9999
                  ELSE DATEDIFF(day, f.last_checkdb, GETDATE())
                END AS int) AS age_days
            FROM sys.databases AS d
            INNER JOIN sys.dm_hadr_database_replica_states AS drs
                    ON drs.database_id = d.database_id
                   AND drs.is_local = 1
                   AND drs.is_primary_replica = 0
            LEFT JOIN found AS f ON f.db = d.name
            WHERE d.name NOT LIKE N'### TEST RESTORE ###%';
            RETURN 0;
        END

        SELECT
            d.name AS db,
            MAX(l.LogDate) AS last_checkdb
        FROM sys.databases AS d
        LEFT JOIN @log AS l
               ON l.Text LIKE N'DBCC CHECKDB (' + REPLACE(REPLACE(REPLACE(d.name, N'[', N'[[]'), N'%', N'[%]'), N'_', N'[_]') + N') %'
        GROUP BY d.name;
        RETURN 0;
    END

    IF @CheckName = N'checkdb_dbinfo'
    BEGIN
        DECLARE @info TABLE (
            ParentObject nvarchar(255) NULL,
            [Object] nvarchar(255) NULL,
            Field nvarchar(255) NULL,
            Value nvarchar(255) NULL
        );
        DECLARE @result TABLE (db sysname NOT NULL, last_checkdb datetime NULL);
        DECLARE @db sysname, @sql nvarchar(600);

        DECLARE dbs CURSOR LOCAL FAST_FORWARD FOR
            SELECT name FROM sys.databases
            WHERE state = 0 AND database_id <> 2
            ORDER BY name;
        OPEN dbs;
        FETCH NEXT FROM dbs INTO @db;
        WHILE @@FETCH_STATUS = 0
        BEGIN
            DELETE FROM @info;
            SET @sql = N'DBCC DBINFO (' + QUOTENAME(@db, '''') + N') WITH TABLERESULTS, NO_INFOMSGS;';
            BEGIN TRY
                INSERT INTO @info (ParentObject, [Object], Field, Value)
                EXEC (@sql);
                INSERT INTO @result (db, last_checkdb)
                SELECT @db, TRY_CONVERT(datetime, NULLIF(MAX(CASE WHEN Field = N'dbi_dbccLastKnownGood' THEN Value END), N''))
                FROM @info;
            END TRY
            BEGIN CATCH
                INSERT INTO @result (db, last_checkdb) VALUES (@db, NULL);
            END CATCH
            FETCH NEXT FROM dbs INTO @db;
        END
        CLOSE dbs;
        DEALLOCATE dbs;

        SELECT db, last_checkdb FROM @result ORDER BY db;
        RETURN 0;
    END

    RAISERROR(N'usp_observability_elevated_checks: unknown @CheckName ''%s''. Use checkdb_secondary_metric, checkdb_errorlog or checkdb_dbinfo.', 16, 1, @CheckName);
    RETURN 1;
END
GO

-- 4. Sign the procedure with the certificate
ADD SIGNATURE TO dbo.usp_observability_elevated_checks
    BY CERTIFICATE [cert_sqlobs_elevated_checks]
    WITH PASSWORD = N'SqlObs-elevated-checks-cert-2026!';
PRINT 'Signed dbo.usp_observability_elevated_checks.';
GO

-- 5. Remove the private key so no further modules can be signed with this certificate.
ALTER CERTIFICATE [cert_sqlobs_elevated_checks] REMOVE PRIVATE KEY;
PRINT 'Removed the certificate private key.';
GO

-- 6. Let the monitoring login execute only this procedure.
IF EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'sql_exporter_mon')
BEGIN
    GRANT EXECUTE ON dbo.usp_observability_elevated_checks TO [sql_exporter_mon];
    PRINT 'Granted EXECUTE on dbo.usp_observability_elevated_checks to sql_exporter_mon.';
END
ELSE
    PRINT 'Login sql_exporter_mon not found; run scripts/create-monitoring-login.sql first, then re-run this script.';
GO

-- 7. Verify
SELECT OBJECT_SCHEMA_NAME(cp.major_id) + N'.' + OBJECT_NAME(cp.major_id) AS signed_object,
       c.name AS certificate_name,
       cp.crypt_type_desc
FROM sys.crypt_properties AS cp
JOIN sys.certificates AS c ON c.thumbprint = cp.thumbprint
WHERE c.name = N'cert_sqlobs_elevated_checks';
GO

/*
-- Teardown (run as sysadmin):
USE [master];
GO
DROP PROCEDURE IF EXISTS dbo.usp_observability_elevated_checks;
DROP LOGIN [sqlobs_elevated_cert_login];
DROP CERTIFICATE [cert_sqlobs_elevated_checks];
GO
-- Then set elevated_checks_enabled: false in alerts.yml and run tools/render_targets.py.
*/
