# Read and validate the phase receipts shared by the hosted launcher diagnostic and its cleanup.
function Read-TracePayloads([string]$Path) {
    $formats = [string[]]@("yyyy-MM-dd'T'HH:mm:ss.fffffff'Z'", "yyyy-MM-dd'T'HH:mm:ss.ffffffzzz",
        "yyyy-MM-dd'T'HH:mm:sszzz")
    foreach ($line in Get-Content -LiteralPath $Path) {
        $parts = $line -split ' ', 2
        $utc = [DateTimeOffset]::MinValue
        if ($parts.Count -ne 2 -or -not [DateTimeOffset]::TryParseExact($parts[0], $formats,
            [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AssumeUniversal, [ref]$utc) -or
            $utc.Offset -ne [TimeSpan]::Zero) {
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

function Get-FallbackTracePatterns([int]$TargetId) {
    "shell-entry attach=True target=$TargetId pid=([1-9]\d{0,9}) created=([1-9]\d{0,17})"
    'cpu-cim-start', 'cpu-cim-return', 'temp-create-start', 'temp-create-return', 'add-type-start',
        'add-type-return', 'fallback-attach-start', 'fallback-attach-return', 'launcher-return'
}

function Assert-StoppedLauncherTrace(
    [string]$TraceDir, [string]$ErrorPath, [int]$RootId, [long]$RootCreated, [hashtable]$Stopped
) {
    $rootFile = "launcher-$RootId.txt"
    $rootStages = @(Read-TracePayloads (Join-Path $TraceDir $rootFile))
    if ($rootStages[0] -cne (Get-LauncherRootPhase $RootId $RootCreated) -or
        @($rootStages -cmatch '^shell-entry(?: |$)').Count -ne 1) {
        throw 'Recorded launcher entry does not match the retained handle.'
    }
    $starts = @($rootStages | Where-Object { $_ -cmatch '^child-start(?:ed)?(?: |$)' })
    $launch = if ($starts.Count -eq 2 -and $starts[0] -ceq 'child-start') {
        [regex]::Match($starts[1], '^child-started pid=([1-9]\d{0,9}) created=([1-9]\d{0,17})$')
    }
    if ($null -eq $launch -or -not $launch.Success -or
        [Array]::IndexOf($rootStages, $starts[1]) -ne [Array]::IndexOf($rootStages, $starts[0]) + 1) {
        throw 'Unique ordered child start phases are unavailable.'
    }
    $childId = [int]$launch.Groups[1].Value
    $childCreated = [long]$launch.Groups[2].Value
    $child = $Stopped[$childId]
    if ($childId -eq $RootId -or $childCreated -le $RootCreated -or $null -eq $child -or
        $child.Parent -ne $RootId -or $child.Created -ne $childCreated) {
        throw 'Child trace identity or exit is unverified.'
    }
    $childFiles = @(Get-ChildItem -LiteralPath $TraceDir -Filter 'child-*.txt' -File)
    if ($childFiles.Count -ne 1 -or $childFiles[0].Name -cne "child-$childId.txt") {
        throw 'Child phase receipt is missing or ambiguous.'
    }
    $childStages = @(Read-TracePayloads $childFiles[0].FullName)
    $attachFiles = @(Get-ChildItem -LiteralPath $TraceDir -Filter 'launcher-*.txt' -File |
        Where-Object { $_.Name -cne $rootFile })
    if (Test-TracePhases $childStages @('inherited-cap-check-start', 'inherited-cap-verified')) {
        if ($attachFiles.Count -ne 0) { throw 'An inherited cap cannot have a fallback receipt.' }
    } else {
        $request = @('inherited-cap-check-start', 'fallback-attach-request')
        $completed = Test-TracePhases $childStages ($request + 'fallback-attach-completed')
        if ($attachFiles.Count -ne 1 -or (-not $completed -and -not (Test-TracePhases $childStages $request))) {
            throw 'Child fallback evidence is incomplete or contradictory.'
        }
        $attachId = [int]($attachFiles[0].BaseName -creplace '^launcher-', '')
        $attach = $Stopped[$attachId]
        if ($attachId -in @($RootId, $childId) -or $null -eq $attach -or $attach.Parent -ne $childId -or
            $attach.Created -le $childCreated -or $attachFiles[0].Name -cne "launcher-$attachId.txt") {
            throw 'Fallback trace identity or exit is unverified.'
        }
        $attachStages = @(Read-TracePayloads $attachFiles[0].FullName)
        $patterns = @(Get-FallbackTracePatterns $childId)
        if (-not (Test-TracePhases $attachStages $patterns -AllowPrefix:(-not $completed))) {
            throw 'Fallback launcher phases are incomplete or out of order.'
        }
        $entry = [regex]::Match($attachStages[0], $patterns[0])
        if ($entry.Groups[1].Value -cne [string]$attachId -or [long]$entry.Groups[2].Value -ne $attach.Created) {
            throw 'Fallback trace entry does not match the stopped process.'
        }
    }
    if (-not $ErrorPath -or (Test-Path -LiteralPath $ErrorPath)) { throw 'Trace writer evidence is incomplete.' }
}
