# Read and validate the phase receipts shared by the hosted launcher diagnostic and its cleanup.
function Test-UtcTimestamp($Value) {
    if ($Value -isnot [string]) { return $false }
    $formats = [string[]]@("yyyy-MM-dd'T'HH:mm:ss.fffffff'Z'", "yyyy-MM-dd'T'HH:mm:ss.ffffffzzz",
        "yyyy-MM-dd'T'HH:mm:sszzz")
    $utc = [DateTimeOffset]::MinValue
    return [DateTimeOffset]::TryParseExact($Value, $formats,
        [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AssumeUniversal, [ref]$utc) -and
        $utc.Offset -eq [TimeSpan]::Zero
}

function Read-TracePayloads([string]$Path) {
    foreach ($line in Get-Content -LiteralPath $Path) {
        $parts = $line -split ' ', 2
        if ($parts.Count -ne 2 -or -not (Test-UtcTimestamp $parts[0])) {
            throw 'Invalid UTC timestamp in phase receipt.'
        }
        $parts[1]
    }
}

function Test-TracePhases {
    param([string[]]$Phases, [string[]]$Patterns, [switch]$AllowPrefix)

    if ($Phases.Count -eq 0 -or $Phases.Count -gt $Patterns.Count -or
        (-not $AllowPrefix -and $Phases.Count -ne $Patterns.Count)) { return $false }
    for ($index = 0; $index -lt $Phases.Count; $index++) {
        if ($Phases[$index] -cnotmatch ('\A(?:' + $Patterns[$index] + ')\z')) { return $false }
    }
    return $true
}

function Get-LauncherRootPhase([int]$LauncherId, [long]$Created) {
    "shell-entry attach=False target=0 pid=$LauncherId created=$Created"
}

function Get-LauncherChildStartPatterns {
    'child-start', 'child-start-return', 'child-started pid=([1-9]\d{0,9}) created=([1-9]\d{0,17})'
}

function Get-LauncherBootstrapPatterns {
    'cpu-cim-start', 'cpu-cim-return', 'temp-create-start', 'temp-create-return', 'add-type-start', 'add-type-return'
}

function Get-FallbackTracePatterns([int]$TargetId) {
    "shell-entry attach=True target=$TargetId pid=([1-9]\d{0,9}) created=([1-9]\d{0,17})"
    Get-LauncherBootstrapPatterns
    'fallback-attach-start', 'fallback-attach-return', 'job-close-start', 'job-close-return', 'launcher-return'
}

function Read-LauncherRootTrace([string]$Path, [int]$RootId, [long]$RootCreated, [switch]$AllowPrefix) {
    $stages = @(Read-TracePayloads $Path)
    $childStart = @(Get-LauncherChildStartPatterns)
    $exitCode = if ($AllowPrefix -and 'launcher-return' -cnotin $stages) { '(0|-?[1-9][0-9]{0,9})' } else { '0' }
    $patterns = @((Get-LauncherRootPhase $RootId $RootCreated)) + @(Get-LauncherBootstrapPatterns) + $childStart + @(
        'stdout-reader-start', 'stdout-stream-start', 'stdout-console-start', 'stdout-copy-start',
        'stderr-reader-start', 'stderr-stream-start', 'stderr-console-start', 'stderr-copy-start',
        'child-exit-wait', 'child-exit-return', 'stdout-drain-start', 'stdout-drain-wait', 'stdout-drain-return',
        'stderr-drain-start', 'stderr-drain-wait', 'stderr-drain-return', "child-exit code=$exitCode",
        'process-dispose-start', 'process-dispose-return', 'job-close-start', 'job-close-return', 'launcher-return')
    if (-not (Test-TracePhases $stages $patterns -AllowPrefix:$AllowPrefix)) {
        throw 'Launcher phases are missing, unknown or out of order.'
    }
    $exitStage = @($stages -clike 'child-exit code=*')
    $childExitedSuccessfully = $exitStage.Count -eq 1 -and [int]::Parse($exitStage[0].Split('=')[1]) -eq 0

    # A prefix can describe an early stall without proving which child the launcher started.
    $childStage = @($stages -clike 'child-started *')
    if ($childStage.Count -eq 0) { throw 'Child start identity is unavailable.' }
    $entry = [regex]::Match($childStage[0], $childStart[2])
    $childId = [int]$entry.Groups[1].Value
    $childCreated = [long]$entry.Groups[2].Value
    if ($childId -eq $RootId -or $childCreated -le $RootCreated) {
        throw 'Launcher trace did not identify a distinct child created after the launcher.'
    }
    @{
        Id = $childId
        Created = $childCreated
        ChildExitReturned = ('child-exit-return' -cin $stages)
        ExitedSuccessfully = $childExitedSuccessfully
    }
}

function Get-ChildTraceBranch([string[]]$Phases, [switch]$AllowPendingFallback) {
    if (Test-TracePhases $Phases @('inherited-cap-check-start', 'inherited-cap-verified')) { return 'inherited' }
    $request = @('inherited-cap-check-start', 'fallback-attach-request')
    if (Test-TracePhases $Phases ($request + 'fallback-attach-completed')) { return 'fallback-completed' }
    if ($AllowPendingFallback -and (Test-TracePhases $Phases $request)) { return 'fallback-pending' }
    throw 'Child phases are incomplete or out of order.'
}

function Assert-StoppedLauncherTrace(
    [string]$TraceDir, [string]$ErrorPath, [int]$RootId, [long]$RootCreated, [hashtable]$Stopped
) {
    $rootFile = "launcher-$RootId.txt"
    $launch = Read-LauncherRootTrace (Join-Path $TraceDir $rootFile) $RootId $RootCreated -AllowPrefix
    $childId = $launch.Id
    $childCreated = $launch.Created
    $validCleanupStates = @('already_exited', 'exited_during_cleanup', 'exited_after_stop_request')
    $child = $Stopped[$childId]
    if ($null -eq $child -or $child.Parent -ne $RootId -or $child.Created -ne $childCreated -or
        $child.State -cnotin $validCleanupStates) {
        throw 'Child trace identity or exit is unverified.'
    }
    if ($launch.ChildExitReturned -and $child.State -cne 'already_exited') {
        throw 'Launcher trace attested child-exit-return for a child found alive during cleanup.'
    }
    $childFiles = @(Get-ChildItem -LiteralPath $TraceDir -Filter 'child-*.txt' -File)
    if ($childFiles.Count -ne 1 -or $childFiles[0].Name -cne "child-$childId.txt") {
        throw 'Child phase receipt is missing or ambiguous.'
    }
    $childStages = @(Read-TracePayloads $childFiles[0].FullName)
    $branch = Get-ChildTraceBranch $childStages -AllowPendingFallback:(-not $launch.ExitedSuccessfully)
    $attachFiles = @(Get-ChildItem -LiteralPath $TraceDir -Filter 'launcher-*.txt' -File |
        Where-Object { $_.Name -cne $rootFile })
    if ($branch -ceq 'inherited') {
        if ($attachFiles.Count -ne 0) { throw 'An inherited cap cannot have a fallback receipt.' }
    } else {
        if ($attachFiles.Count -ne 1) {
            throw 'Child fallback evidence is incomplete or contradictory.'
        }
        $attachId = [int]($attachFiles[0].BaseName -creplace '^launcher-', '')
        $attach = $Stopped[$attachId]
        if ($attachId -in @($RootId, $childId) -or $null -eq $attach -or $attach.Parent -ne $childId -or
            $attach.Created -le $childCreated -or $attachFiles[0].Name -cne "launcher-$attachId.txt" -or
            $attach.State -cnotin $validCleanupStates) {
            throw 'Fallback trace identity or exit is unverified.'
        }
        if ($branch -ceq 'fallback-completed' -and $attach.State -cne 'already_exited') {
            throw 'Child trace attested fallback-attach-completed for a fallback launcher found alive during cleanup.'
        }
        $attachStages = @(Read-TracePayloads $attachFiles[0].FullName)
        $patterns = @(Get-FallbackTracePatterns $childId)
        if (-not (Test-TracePhases $attachStages $patterns -AllowPrefix:($branch -ceq 'fallback-pending'))) {
            throw 'Fallback launcher phases are incomplete or out of order.'
        }
        $entry = [regex]::Match($attachStages[0], $patterns[0])
        if ($entry.Groups[1].Value -cne [string]$attachId -or [long]$entry.Groups[2].Value -ne $attach.Created) {
            throw 'Fallback trace entry does not match the stopped process.'
        }
    }
    if (-not $ErrorPath -or (Test-Path -LiteralPath $ErrorPath)) { throw 'Trace writer evidence is incomplete.' }
}

function Assert-TraceTimestamp($Value, [string]$Field) {
    # ConvertFrom-Json in Windows PowerShell 5.1 can decode fractions as Decimal.
    if ($Value -isnot [double] -and $Value -isnot [decimal] -and $Value -isnot [long] -and $Value -isnot [int]) {
        $kind = if ($null -eq $Value) { 'null' } else { $Value.GetType().Name }
        throw "Trace timestamp $Field must be a JSON number. Received $kind."
    }
    if ($Value -lt 0 -or [double]::IsInfinity($Value) -or [double]::IsNaN($Value)) {
        throw "Trace timestamp $Field must be finite and nonnegative."
    }
}

function Test-ZeroExitCode($Value) {
    ($Value -is [long] -or $Value -is [int]) -and $Value -eq 0
}

function Assert-PassingLauncherParentTrace($Parent) {
    $expectedFields = @('utc', 'launcherPid', 'launcherCreated', 'windowStarted', 'deadline', 'capturedAt', 'timedOut',
        'exitTiming', 'exitObservation', 'sampleSource', 'sampleStarted', 'sampleFinished', 'sampleExitCode',
        'pipeEof', 'pipeErrors')
    foreach ($field in $expectedFields) {
        if ($null -eq $Parent.PSObject.Properties[$field]) { throw "Missing parent receipt field $field." }
    }
    foreach ($prop in $Parent.PSObject.Properties) {
        if ($prop.Name -cnotin $expectedFields) { throw "Unexpected parent receipt field $($prop.Name)." }
    }
    if (-not (Test-UtcTimestamp $Parent.utc)) { throw 'Invalid UTC timestamp in parent receipt.' }
    foreach ($field in @('windowStarted', 'deadline', 'capturedAt', 'sampleStarted', 'sampleFinished')) {
        Assert-TraceTimestamp $Parent.$field $field
    }
    $deadline = $Parent.deadline
    $windowStart = $Parent.windowStarted
    $capturedAt = $Parent.capturedAt
    if ($Parent.exitTiming -isnot [string] -or $Parent.timedOut -isnot [bool] -or $Parent.timedOut -or
        ($Parent.launcherPid -isnot [int] -and $Parent.launcherPid -isnot [long]) -or $Parent.launcherPid -le 0 -or
        $Parent.launcherPid -gt [int]::MaxValue -or
        ($Parent.launcherCreated -isnot [long] -and $Parent.launcherCreated -isnot [int]) -or
        $Parent.launcherCreated -le 0 -or
        [Math]::Abs(($deadline - $windowStart) - 45) -gt 0.000001 -or
        $Parent.sampleSource -cnotin @('communicate', 'poll') -or
        $Parent.sampleStarted -lt $windowStart -or $Parent.sampleStarted -gt $Parent.sampleFinished -or
        ($Parent.sampleSource -ceq 'communicate' -and $Parent.sampleStarted -ne $Parent.sampleFinished) -or
        $Parent.sampleFinished -gt $capturedAt -or
        -not (Test-ZeroExitCode $Parent.sampleExitCode)) {
        throw 'Invalid parent exit sample in a passing test.'
    }
    if ($Parent.pipeErrors -isnot [pscustomobject] -or $Parent.pipeEof -isnot [pscustomobject]) {
        throw 'Missing parent pipe evidence.'
    }
    foreach ($prop in $Parent.pipeErrors.PSObject.Properties) {
        if ($prop.Name -cnotin @('stdout', 'stderr')) { throw "Unexpected pipe error field $($prop.Name)." }
    }
    foreach ($prop in $Parent.pipeEof.PSObject.Properties) {
        if ($prop.Name -cnotin @('stdout', 'stderr')) { throw "Unexpected pipe EOF field $($prop.Name)." }
    }
    foreach ($stream in @('stdout', 'stderr')) {
        $errorField = $Parent.pipeErrors.PSObject.Properties[$stream]
        $eofField = $Parent.pipeEof.PSObject.Properties[$stream]
        if ($null -eq $errorField -or $null -ne $errorField.Value -or $null -eq $eofField) {
            throw "Missing pipe evidence or a read error for $stream."
        }
        Assert-TraceTimestamp $eofField.Value "pipeEof.$stream"
        if ($eofField.Value -gt $deadline -or $eofField.Value -lt $windowStart -or
            $eofField.Value -gt $Parent.sampleStarted) {
            throw "Invalid by-deadline pipe evidence for $stream."
        }
    }
    $exit = $Parent.exitObservation
    if ($null -ne $exit) {
        if ($exit -isnot [pscustomobject]) { throw 'Invalid launcher exit observer evidence.' }
        $exitProps = @($exit.PSObject.Properties.Name)
        $hasCode = $null -ne $exit.PSObject.Properties['code']
        $hasError = $null -ne $exit.PSObject.Properties['error']
        if ($null -eq $exit.PSObject.Properties['at'] -or $hasCode -eq $hasError -or $exitProps.Count -ne 2) {
            throw 'Invalid launcher exit observer evidence.'
        }
        Assert-TraceTimestamp $exit.at 'exitObservation.at'
        if ($exit.at -lt $windowStart -or $exit.at -gt $capturedAt -or
            ($hasCode -and -not (Test-ZeroExitCode $exit.code)) -or
            ($hasError -and ($exit.error -isnot [string] -or [string]::IsNullOrWhiteSpace($exit.error)))) {
            throw 'Invalid launcher exit observer evidence.'
        }
    }
    $exitTiming = if ($null -ne $exit -and $null -ne $exit.PSObject.Properties['code'] -and $exit.at -le $deadline) {
        'observer_by_deadline'
    } elseif ($Parent.sampleFinished -le $deadline) {
        "$($Parent.sampleSource)_by_deadline"
    } else {
        'unproved'
    }
    if ($exitTiming -ceq 'unproved' -or $Parent.exitTiming -cne $exitTiming) {
        throw 'Passing test did not retain consistent by-deadline exit evidence.'
    }
}
