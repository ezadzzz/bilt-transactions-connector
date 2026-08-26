<#
.SYNOPSIS
Exports a Bilt date range and runs the guarded Empower uploader.

.DESCRIPTION
Defaults to today and the preceding 29 days. Use -DryRun to preview without
Empower writes, or pass explicit dates for a calendar-month backfill.
#>
[CmdletBinding()]
param(
    [datetime]$StartDate,
    [datetime]$EndDate,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
trap {
    Write-Error $_
    exit 1
}

$today = (Get-Date).Date
$hasStartDate = $PSBoundParameters.ContainsKey("StartDate")
$hasEndDate = $PSBoundParameters.ContainsKey("EndDate")
if ($hasStartDate -xor $hasEndDate) {
    [Console]::Error.WriteLine("StartDate and EndDate must be supplied together.")
    exit 2
}
if (-not $hasStartDate) {
    $StartDate = $today.AddDays(-29)
    $EndDate = $today
}
if ($StartDate.Date -gt $EndDate.Date) {
    [Console]::Error.WriteLine("StartDate must be on or before EndDate.")
    exit 2
}

$start = $StartDate.ToString("yyyy-MM-dd")
$end = $EndDate.ToString("yyyy-MM-dd")
$exportPath = Join-Path $env:LOCALAPPDATA "BiltEmpowerConnector\exports\transactions_${start}_${end}.csv"

& python -m bilt.retrieve_transactions --start-date $start --end-date $end --output $exportPath
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$uploadArguments = @("-m", "empower.upload_transactions", $exportPath)
if ($DryRun) { $uploadArguments += "--dry-run" }
& python @uploadArguments
exit $LASTEXITCODE
