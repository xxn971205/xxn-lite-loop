# 5.10 Thin PowerShell guard hook for xxn-lite-loop (PowerShell 5.1 & pwsh 7).
# Intentionally omits top-level param(...) so caller flags are never hijacked.
# Normal path delegates directly to `loop guard` (Python `guard_hook.py` handles
# stdin JSON and C8 scope priority). Fallback path (only when `loop` is missing
# or crashes) allows outside-Loop workspaces by physical PWD prefix and fails
# closed inside Loop home or when an explicit session root is present.

$scriptArgs = @($args)

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding = $utf8NoBom
try { [Console]::InputEncoding = $utf8NoBom } catch {}
try { [Console]::OutputEncoding = $utf8NoBom } catch {}

$isWinHost = ([System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT)
$isCaseInsensitive = $isWinHost
if (-not $isWinHost) {
    try {
        $isCaseInsensitive = [System.Runtime.InteropServices.RuntimeInformation]::IsOSPlatform(
            [System.Runtime.InteropServices.OSPlatform]::OSX
        )
    } catch { $isCaseInsensitive = $false }
}
$pathCmp = if ($isCaseInsensitive) { [System.StringComparison]::OrdinalIgnoreCase } else { [System.StringComparison]::Ordinal }

$DECISION_JSON_ALLOW = '{"decision":"allow"}'
$DECISION_JSON_DENY = '{"decision":"deny","reason":"LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"}'
$CLI_ALLOW = '{"allowed":true,"outside_loop_home":true,"reason":"loop unavailable outside loop home"}'
$CLI_DENY = '{"allowed":false,"reason":"LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"}'

function Write-Utf8Line {
    param([bool]$IsErr, [string]$Text)
    try {
        $bytes = $utf8NoBom.GetBytes($Text + "`n")
        $stream = if ($IsErr) { [Console]::OpenStandardError() } else { [Console]::OpenStandardOutput() }
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Flush()
    } catch {
        if ($IsErr) { try { [Console]::Error.WriteLine($Text) } catch {} }
        else { try { [Console]::Out.WriteLine($Text) } catch {} }
    }
}

function Emit-Allow {
    param([string]$Proto)
    if ($Proto -ceq "decision-json") { Write-Utf8Line $false $DECISION_JSON_ALLOW }
    elseif ($Proto -ceq "cli") { Write-Utf8Line $false $CLI_ALLOW }
    exit 0
}

function Emit-FailClosed {
    param([string]$Proto, [string]$Reason)
    Write-Utf8Line $true ("LOOP GUARD FAIL-CLOSED: " + $Reason)
    if ($Proto -ceq "decision-json") {
        Write-Utf8Line $false $DECISION_JSON_DENY
        exit 0
    }
    if ($Proto -ceq "cli") {
        Write-Utf8Line $false $CLI_DENY
    }
    exit 2
}

function Has-EnvKey {
    param([string]$Name)
    foreach ($entry in [System.Environment]::GetEnvironmentVariables().GetEnumerator()) {
        if ([string]::Equals([string]$entry.Key, $Name, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function Quote-WinArg {
    param([string]$Arg)
    if ($null -eq $Arg -or $Arg.Length -eq 0) { return '""' }
    if ($Arg -notmatch '[\s"]') { return $Arg }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('"')
    $bs = 0
    foreach ($ch in $Arg.ToCharArray()) {
        if ($ch -eq '\') { $bs++ }
        elseif ($ch -eq '"') {
            [void]$sb.Append(('\' * ($bs * 2 + 1)) + '"')
            $bs = 0
        } else {
            if ($bs -gt 0) { [void]$sb.Append('\' * $bs); $bs = 0 }
            [void]$sb.Append($ch)
        }
    }
    if ($bs -gt 0) { [void]$sb.Append('\' * ($bs * 2)) }
    [void]$sb.Append('"')
    return $sb.ToString()
}

function Normalize-PhysicalDir {
    param([string]$RawPath)
    if ([string]::IsNullOrEmpty($RawPath)) { return $null }
    try {
        $full = [System.IO.Path]::GetFullPath($RawPath)
        $root = [System.IO.Path]::GetPathRoot($full)
        $rel = $full.Substring($root.Length)
        $cur = $root
        foreach ($seg in ($rel -split '[\\/]+')) {
            if ([string]::IsNullOrEmpty($seg)) { continue }
            $next = Join-Path $cur $seg
            if (Test-Path -LiteralPath $next) {
                $item = Get-Item -LiteralPath $next -Force -ErrorAction SilentlyContinue
                if ($null -ne $item) {
                    $resolved = $null
                    if ($item.PSObject.Methods['ResolveLinkTarget']) {
                        try {
                            $tInfo = $item.ResolveLinkTarget($true)
                            if ($null -ne $tInfo) { $resolved = $tInfo.FullName }
                        } catch {}
                    }
                    if ([string]::IsNullOrEmpty($resolved) -and $item.PSObject.Properties['Target'] -and $item.Target) {
                        $t = if ($item.Target -is [array]) { [string]$item.Target[0] } else { [string]$item.Target }
                        if (-not [string]::IsNullOrEmpty($t)) {
                            $resolved = if ([System.IO.Path]::IsPathRooted($t)) { $t } else { Join-Path $cur $t }
                        }
                    }
                    $next = if (-not [string]::IsNullOrEmpty($resolved)) { [System.IO.Path]::GetFullPath($resolved) } else { $item.FullName }
                }
            }
            $cur = $next
        }
        $full = [System.IO.Path]::GetFullPath($cur)
    } catch {
        return $null
    }
    $root = [System.IO.Path]::GetPathRoot($full)
    if ($full -ne $root) { $full = $full.TrimEnd('\', '/') }
    return $full
}

# 1. Inspect flags (preserving $scriptArgs untouched for pass-through).
$reqProto = "auto"
$protoErr = $null
$hasJson = $false
$hasStdinJson = $false
$hasShell = $false
$hasSessionRoot = $false
$hasRequireSr = $false
$hasPrintPaths = $false
$hasCmdArgs = $false
$afterDdash = $false
$cmdStartIdx = -1

$i = 0
while ($i -lt $scriptArgs.Count) {
    $a = [string]$scriptArgs[$i]
    if ($afterDdash) { $hasCmdArgs = $true; break }
    if ($a -ceq "--") { $afterDdash = $true; $i++; continue }
    if ($a -ceq "--protocol") {
        if ($i + 1 -lt $scriptArgs.Count) { $reqProto = [string]$scriptArgs[$i + 1]; $i += 2; continue }
        $protoErr = "missing value for --protocol"; break
    }
    if ($a.StartsWith("--protocol=", [System.StringComparison]::Ordinal)) { $reqProto = $a.Substring(11); $i++; continue }
    if ($a -ceq "--shell") { $hasShell = $true; $i += 2; continue }
    if ($a.StartsWith("--shell=", [System.StringComparison]::Ordinal)) { $hasShell = $true; $i++; continue }
    if ($a -ceq "--session-root") { $hasSessionRoot = $true; $i += 2; continue }
    if ($a.StartsWith("--session-root=", [System.StringComparison]::Ordinal)) { $hasSessionRoot = $true; $i++; continue }
    if ($a -ceq "--require-session-root") { $hasRequireSr = $true; $i++; continue }
    if ($a -ceq "--config" -or $a -ceq "--store") { $i += 2; continue }
    if ($a.StartsWith("--config=", [System.StringComparison]::Ordinal) -or $a.StartsWith("--store=", [System.StringComparison]::Ordinal)) { $i++; continue }
    if ($a -ceq "--json") { $hasJson = $true; $i++; continue }
    if ($a -ceq "--stdin-json") { $hasStdinJson = $true; $i++; continue }
    if ($a -ceq "--print-hook-paths") { $hasPrintPaths = $true; $i++; continue }
    $hasCmdArgs = $true
    $cmdStartIdx = $i
    break
}

if ($reqProto -ceq "auto" -and (Has-EnvKey "XXN_LOOP_GUARD_PROTOCOL")) {
    $reqProto = [string]$env:XXN_LOOP_GUARD_PROTOCOL
}
if ($null -ne $protoErr -or ($reqProto -cnotin @("auto", "cli", "exit-code", "decision-json"))) {
    Emit-FailClosed "exit-code" ($(if ($protoErr) { $protoErr } else { "invalid guard protocol: " + $reqProto }))
}

$useStdin = $false
$useEnvCmd = $false
if (-not $hasPrintPaths -and -not $hasCmdArgs -and -not $afterDdash) {
    if ($hasStdinJson) { $useStdin = $true }
    elseif (-not [string]::IsNullOrEmpty($env:XXN_LOOP_GUARD_COMMAND)) { $useEnvCmd = $true }
    else { $useStdin = $true }
}

function Resolve-FallbackProto {
    if ($reqProto -cne "auto") { return $reqProto }
    if ($hasJson -or (-not $useStdin)) { return "cli" }
    $raw = ""
    try {
        if ([Console]::IsInputRedirected) { $raw = [Console]::In.ReadToEnd() }
    } catch {}
    foreach ($m in @('"toolCall"', '"hookEventName"', '"conversationId"', '"workspacePaths"', '"CommandLine"')) {
        if ($raw.IndexOf($m, [System.StringComparison]::Ordinal) -ge 0) { return "decision-json" }
    }
    return "exit-code"
}

function Fallback-Decide {
    param([string]$Reason)
    $fbProto = Resolve-FallbackProto
    if ($hasSessionRoot -or $hasRequireSr -or (Has-EnvKey "XXN_LOOP_SESSION_ROOT")) {
        Emit-FailClosed $fbProto ($Reason + " (explicit session root)")
    }
    $userHome = if (-not [string]::IsNullOrEmpty($env:USERPROFILE)) { $env:USERPROFILE } else { $env:HOME }
    $rawHome = [string]$env:XXN_LOOP_HOME
    if ([string]::IsNullOrEmpty($rawHome)) {
        if ([string]::IsNullOrEmpty($userHome)) { Emit-FailClosed $fbProto ($Reason + " (HOME unset)") }
        $rawHome = Join-Path $userHome ".xxn-loop"
    } elseif ($rawHome -ceq "~") {
        $rawHome = $userHome
    } elseif ($rawHome.StartsWith("~/") -or $rawHome.StartsWith("~\")) {
        $rawHome = Join-Path $userHome $rawHome.Substring(2)
    }
    if ([string]::IsNullOrEmpty($rawHome)) { Emit-FailClosed $fbProto ($Reason + " (empty loop home)") }
    $homeItem = Get-Item -LiteralPath $rawHome -Force -ErrorAction SilentlyContinue
    if ($null -ne $homeItem -and (-not (Test-Path -LiteralPath $rawHome))) {
        Emit-FailClosed $fbProto ($Reason + " (dangling XXN_LOOP_HOME)")
    }
    if (-not (Test-Path -LiteralPath $rawHome)) {
        Emit-Allow $fbProto
    }
    $realHome = Normalize-PhysicalDir $rawHome
    $realPwd = Normalize-PhysicalDir $PWD.Path
    if ($null -eq $realHome -or $null -eq $realPwd) {
        Emit-FailClosed $fbProto ($Reason + " (cannot resolve path)")
    }
    $sep = [System.IO.Path]::DirectorySeparatorChar
    $altSep = [System.IO.Path]::AltDirectorySeparatorChar
    if ([string]::Equals($realPwd, $realHome, $pathCmp) -or
        $realPwd.StartsWith($realHome + $sep, $pathCmp) -or
        $realPwd.StartsWith($realHome + $altSep, $pathCmp)) {
        Emit-FailClosed $fbProto ($Reason + " (inside Loop home)")
    }
    Emit-Allow $fbProto
}

# 2. Locate `loop` executable (XXN_LOOP_BIN > PATH > sibling repo .venv).
$loopBin = $null
if (Has-EnvKey "XXN_LOOP_BIN") {
    $cand = [string]$env:XXN_LOOP_BIN
    if (-not [string]::IsNullOrEmpty($cand) -and (Test-Path -LiteralPath $cand -PathType Leaf)) {
        $loopBin = $cand
    } else {
        Fallback-Decide "XXN_LOOP_BIN is not executable"
    }
} else {
    $cmd = Get-Command loop -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $cmd -and -not [string]::IsNullOrEmpty($cmd.Source)) {
        $loopBin = $cmd.Source
    } else {
        $repoRoot = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))
        $venvCand = if ($isWinHost) { Join-Path $repoRoot ".venv\Scripts\loop.exe" } else { Join-Path $repoRoot ".venv/bin/loop" }
        if (Test-Path -LiteralPath $venvCand -PathType Leaf) {
            $loopBin = $venvCand
        } else {
            Fallback-Decide "loop CLI not found"
        }
    }
}

# 3. Build pass-through args and run `loop guard`.
$passArgs = New-Object System.Collections.Generic.List[string]
[void]$passArgs.Add("guard")
if (-not $hasPrintPaths -and -not $hasShell) {
    [void]$passArgs.Add("--shell")
    [void]$passArgs.Add("powershell")
}
if ($useStdin -and -not $hasStdinJson) {
    [void]$passArgs.Add("--stdin-json")
}
for ($k = 0; $k -lt $scriptArgs.Count; $k++) {
    if ($k -eq $cmdStartIdx) { [void]$passArgs.Add("--") }
    [void]$passArgs.Add([string]$scriptArgs[$k])
}
if ($useEnvCmd) {
    [void]$passArgs.Add("--")
    [void]$passArgs.Add([string]$env:XXN_LOOP_GUARD_COMMAND)
}

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $loopBin
$psi.WorkingDirectory = $PWD.Path
$psi.UseShellExecute = $false
$psi.RedirectStandardInput = $useStdin
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$psi.StandardOutputEncoding = $utf8NoBom
$psi.StandardErrorEncoding = $utf8NoBom
if ($psi.PSObject.Properties['ArgumentList'] -and (-not $isWinHost)) {
    foreach ($pa in $passArgs) { [void]$psi.ArgumentList.Add($pa) }
} else {
    $psi.Arguments = (($passArgs | ForEach-Object { Quote-WinArg $_ }) -join ' ')
}

$proc = New-Object System.Diagnostics.Process
$proc.StartInfo = $psi
try {
    [void]$proc.Start()
} catch {
    Fallback-Decide ("failed to start loop: " + $_.Exception.Message)
}

$outTask = $proc.StandardOutput.ReadToEndAsync()
$errTask = $proc.StandardError.ReadToEndAsync()
if ($useStdin) {
    try {
        if ([Console]::IsInputRedirected) {
            $inBytes = [System.IO.MemoryStream]::new()
            [Console]::OpenStandardInput().CopyTo($inBytes)
            $buf = $inBytes.ToArray()
            $proc.StandardInput.BaseStream.Write($buf, 0, $buf.Length)
            $proc.StandardInput.BaseStream.Flush()
        }
    } catch {}
    try { $proc.StandardInput.Close() } catch {}
}
$proc.WaitForExit()
$outText = $outTask.GetAwaiter().GetResult()
$errText = $errTask.GetAwaiter().GetResult()
$rc = $proc.ExitCode

if ($reqProto -ceq "decision-json") {
    $trimmed = if ($null -ne $outText) { $outText.TrimEnd("`r", "`n") } else { "" }
    $validJson = $false
    if ($rc -eq 0 -and -not [string]::IsNullOrEmpty($trimmed) -and $trimmed.IndexOf("`n") -lt 0 -and $trimmed.IndexOf("`r") -lt 0) {
        try {
            $obj = $trimmed | ConvertFrom-Json -ErrorAction Stop
            $props = @($obj.PSObject.Properties | ForEach-Object { $_.Name })
            if ($props.Count -eq 1 -and $props[0] -ceq "decision" -and $obj.decision -ceq "allow") { $validJson = $true }
            elseif ($props.Count -eq 2 -and ($props -ccontains "decision") -and ($props -ccontains "reason") -and $obj.decision -ceq "deny" -and ($obj.reason -is [string])) { $validJson = $true }
        } catch {}
    }
    if ($validJson) {
        if (-not [string]::IsNullOrEmpty($errText)) {
            $eb = $utf8NoBom.GetBytes($errText)
            [Console]::OpenStandardError().Write($eb, 0, $eb.Length)
        }
        Write-Utf8Line $false $trimmed
        exit 0
    }
    Fallback-Decide ("loop guard failed (rc=" + $rc + ")")
}

if ($rc -eq 0 -or $rc -eq 2) {
    if (-not [string]::IsNullOrEmpty($outText)) {
        $ob = $utf8NoBom.GetBytes($outText)
        [Console]::OpenStandardOutput().Write($ob, 0, $ob.Length)
    }
    if (-not [string]::IsNullOrEmpty($errText)) {
        $eb = $utf8NoBom.GetBytes($errText)
        [Console]::OpenStandardError().Write($eb, 0, $eb.Length)
    }
    exit $rc
}
Fallback-Decide ("loop guard exited unexpectedly (rc=" + $rc + ")")
