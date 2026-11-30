<#
.SYNOPSIS
    Safe logical backup wrapper for PostgreSQL 17.6 (defaults to -DryRun).
.NOTES
    Windows ACLs: Restrict OutputDir to current user (`icacls <dir> /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F"`).
    Retention: Delete encrypted dump artifacts once Pro/PITR is enabled or drill closes.
    SSD Limitation: Plaintext file deletion (`Remove-Item` / `unlink`) does not guarantee physical flash block erasure
    due to SSD wear-leveling/TRIM; always keep plaintext dumps only on BitLocker-encrypted volumes and delete promptly
    after AES-256-GCM verification succeeds.
#>
[CmdletBinding()]
param(
    [string]$PgDumpPath = "D:\pg176\bin\pg_dump.exe",
    [string]$DbHost = "aws-1-eu-north-1.pooler.supabase.com",
    [int]$Port = 5432,
    [string]$Database = "postgres",
    [string]$User = "postgres.ccejhzadokkjssjiwmxt",
    [string]$OutputDir = "D:\automio_recovery_dumps",
    [string]$PythonExe = "python",
    [switch]$DryRun = $true,
    [switch]$AuthorizeProductionReadOnlyDump = $false,
    [string]$AuthorizationReference = ""
)

$ErrorActionPreference = "Stop"
$ProdRef = "ccejhzadokkjssjiwmxt"

if (-not $DryRun -and ($DbHost -match $ProdRef -or $User -match $ProdRef)) {
    if (-not $AuthorizeProductionReadOnlyDump -or [string]::IsNullOrWhiteSpace($AuthorizationReference)) {
        throw "FAIL CLOSED: Production logical dump requires -AuthorizeProductionReadOnlyDump and -AuthorizationReference."
    }
}

if ($DryRun) {
    Write-Output "DRY_RUN_OK: host=$DbHost port=$Port db=$Database user=$User pg_dump=$PgDumpPath out=$OutputDir"
    exit 0
}

if (-not (Test-Path $PgDumpPath)) {
    throw "pg_dump not found at $PgDumpPath (PG 17.x required to match PostgreSQL 17.6)."
}
$ver = & $PgDumpPath --version
if ($ver -notmatch "17\.") {
    throw "Version mismatch: expected PostgreSQL 17.x pg_dump, got '$ver'."
}

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
icacls $OutputDir /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" | Out-Null

$stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
$plainDump = Join-Path $OutputDir "automio_public_$stamp.dump"
$encDump = "$plainDump.enc"
$pgPassFile = Join-Path ([System.IO.Path]::GetTempPath()) "automio_pgpass_$([guid]::NewGuid().ToString('N')).conf"
$cryptoScript = Join-Path $PSScriptRoot "recovery_crypto.py"

try {
    if ($env:AUTOMIO_PGPASSWORD) {
        $escapedPwd = $env:AUTOMIO_PGPASSWORD.Replace("\", "\\").Replace(":", "\:")
        [System.IO.File]::WriteAllText($pgPassFile, "${DbHost}:${Port}:${Database}:${User}:${escapedPwd}`n")
    } else {
        $sec = Read-Host -Prompt "Enter PostgreSQL password for $User" -AsSecureString
        $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
        try {
            $plainPwd = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
            $escapedPwd = $plainPwd.Replace("\", "\\").Replace(":", "\:")
            [System.IO.File]::WriteAllText($pgPassFile, "${DbHost}:${Port}:${Database}:${User}:${escapedPwd}`n")
        } finally {
            [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
            $plainPwd = $null
        }
    }
    icacls $pgPassFile /inheritance:r /grant:r "$($env:USERNAME):F" | Out-Null

    $env:PGPASSFILE = $pgPassFile
    $env:PGSSLMODE = "require"
    & $PgDumpPath -h $DbHost -p $Port -U $User -d $Database -Fc --schema=public --no-owner --no-acl -f $plainDump
    if ($LASTEXITCODE -ne 0) {
        throw "pg_dump failed with exit code $LASTEXITCODE"
    }

    & $PythonExe $cryptoScript encrypt-and-verify --src $plainDump --dst $encDump --delete-plaintext
    if ($LASTEXITCODE -ne 0) {
        throw "Encryption/verification failed; plaintext retained at $plainDump"
    }
} finally {
    Remove-Item Env:PGPASSFILE -ErrorAction SilentlyContinue
    if (Test-Path $pgPassFile) {
        Remove-Item -Force $pgPassFile
    }
}
