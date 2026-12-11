# 5.10 Thin PowerShell guard hook for xxn-lite-loop (PowerShell 5.1 & pwsh 7).
# Intentionally omits top-level param(...) so caller flags are never hijacked.
# Fast-path checks pwd, bounded stdin (<=64KB), and parsed payload dirs before
# spawning `loop guard`. Fallback fails closed in Loop home, claimed worktrees,
# or explicit session roots without unbounded stdin reads.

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

$script:loopHomeInit = $false; $script:loopHomeReal = $null; $script:loopHomeErr = $null
$script:dirFailReason = $null; $script:pwdChecked = $false; $script:pwdManaged = $false
$script:payloadManaged = $false; $script:needPy = $false; $script:stdinInfo = $null

function Write-Utf8Raw {
    param([bool]$IsErr, [string]$Text)
    if ([string]::IsNullOrEmpty($Text)) { return }
    try {
        $bytes = $utf8NoBom.GetBytes($Text)
        $stream = if ($IsErr) { [Console]::OpenStandardError() } else { [Console]::OpenStandardOutput() }
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Flush()
    } catch {
        if ($IsErr) { try { [Console]::Error.Write($Text) } catch {} }
        else { try { [Console]::Out.Write($Text) } catch {} }
    }
}

function Write-Utf8Line { param([bool]$IsErr, [string]$Text); Write-Utf8Raw $IsErr ($Text + "`n") }

function Emit-Allow {
    param([string]$Proto)
    if ($Proto -ceq "decision-json") { Write-Utf8Line $false $DECISION_JSON_ALLOW }
    elseif ($Proto -ceq "cli") { Write-Utf8Line $false $CLI_ALLOW }
    exit 0
}

function Emit-FailClosed {
    param([string]$Proto, [string]$Reason)
    Write-Utf8Line $true ("LOOP GUARD FAIL-CLOSED: " + $Reason)
    if ($Proto -ceq "decision-json") { Write-Utf8Line $false $DECISION_JSON_DENY; exit 0 }
    if ($Proto -ceq "cli") { Write-Utf8Line $false $CLI_DENY }
    exit 2
}

function Has-EnvKey {
    param([string]$Name)
    foreach ($entry in [System.Environment]::GetEnvironmentVariables().GetEnumerator()) {
        if ([string]::Equals([string]$entry.Key, $Name, [System.StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

function Parse-TimeoutSeconds {
    param([string]$Raw)
    if ([string]::IsNullOrEmpty($Raw) -or ($Raw -cne $Raw.Trim())) { return $null }
    $val = 0.0
    $ok = [double]::TryParse($Raw, [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$val)
    if (-not $ok -or [double]::IsNaN($val) -or [double]::IsInfinity($val) -or $val -le 0.0) { return $null }
    return $val
}

function Test-ValidDecisionJson {
    param([string]$RawText)
    if ([string]::IsNullOrEmpty($RawText)) { return $false }
    $trimmed = $RawText.TrimEnd("`r", "`n")
    if ([string]::IsNullOrEmpty($trimmed) -or $trimmed.IndexOf("`n") -ge 0 -or $trimmed.IndexOf("`r") -ge 0) { return $false }
    foreach ($ch in $trimmed.ToCharArray()) { if ([int]$ch -lt 32) { return $false } }
    try { $obj = $trimmed | ConvertFrom-Json -ErrorAction Stop } catch { return $false }
    if ($null -eq $obj -or (-not ($obj -is [System.Management.Automation.PSCustomObject]))) { return $false }
    $props = @($obj.PSObject.Properties | ForEach-Object { $_.Name })
    if ($props.Count -eq 1 -and $props[0] -ceq "decision") { return (($obj.decision -is [string]) -and ($obj.decision -ceq "allow")) }
    if ($props.Count -eq 2 -and ($props -ccontains "decision") -and ($props -ccontains "reason")) {
        return (($obj.decision -is [string]) -and ($obj.decision -ceq "deny") -and ($obj.reason -is [string]))
    }
    return $false
}

function Stop-ProcessTree {
    param([System.Diagnostics.Process]$Proc)
    if ($null -eq $Proc) { return }
    try { if ($Proc.HasExited) { return } } catch { return }
    $killed = $false
    try { $Proc.Kill($true); $killed = $true } catch {}
    if (-not $killed) {
        if ($isWinHost) {
            try {
                $tkPsi = New-Object System.Diagnostics.ProcessStartInfo
                $tkPsi.FileName = "taskkill.exe"; $tkPsi.Arguments = ("/PID " + $Proc.Id + " /T /F")
                $tkPsi.UseShellExecute = $false; $tkPsi.CreateNoWindow = $true
                $tkPsi.RedirectStandardOutput = $true; $tkPsi.RedirectStandardError = $true
                $tk = [System.Diagnostics.Process]::Start($tkPsi)
                if ($null -ne $tk) { [void]$tk.WaitForExit(2000); $tk.Dispose() }
            } catch {}
        }
        try { if (-not $Proc.HasExited) { $Proc.Kill() } } catch {}
    }
    try { [void]$Proc.WaitForExit(1000) } catch {}
}

function Quote-WinArg {
    param([string]$Arg)
    if ($null -eq $Arg -or $Arg.Length -eq 0) { return '""' }
    if ($Arg -notmatch '[\s"]') { return $Arg }
    $sb = New-Object System.Text.StringBuilder; [void]$sb.Append('"'); $bs = 0
    foreach ($ch in $Arg.ToCharArray()) {
        if ($ch -eq '\') { $bs++ }
        elseif ($ch -eq '"') { [void]$sb.Append(('\' * ($bs * 2 + 1)) + '"'); $bs = 0 }
        else { if ($bs -gt 0) { [void]$sb.Append('\' * $bs); $bs = 0 }; [void]$sb.Append($ch) }
    }
    if ($bs -gt 0) { [void]$sb.Append('\' * ($bs * 2)) }
    [void]$sb.Append('"'); return $sb.ToString()
}

function Strip-WinExtPrefix {
    param([string]$P)
    if ($P -match '^(?:\\\\\?|\\\?\?)\\UNC\\') { return '\\' + $P.Substring(8) }
    if ($P -match '^(?:\\\\\?|\\\?\?)\\[A-Za-z]:') { return $P.Substring(4) }
    return $P
}

function Normalize-PhysicalDir {
    param([string]$RawPath)
    if ([string]::IsNullOrEmpty($RawPath)) { return $null }
    $RawPath = Strip-WinExtPrefix $RawPath
    if ($RawPath -match '^(?:\\\\|//)[?.][\\/]' -or $RawPath -match '^[A-Za-z]:(?![\\/])') { return $null }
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
                            $t = Strip-WinExtPrefix $t
                            $resolved = if ([System.IO.Path]::IsPathRooted($t)) { $t } else { Join-Path $cur $t }
                        }
                    }
                    $next = if (-not [string]::IsNullOrEmpty($resolved)) { [System.IO.Path]::GetFullPath((Strip-WinExtPrefix $resolved)) } else { $item.FullName }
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

function Resolve-LoopHome {
    if ($script:loopHomeInit) { return ($null -eq $script:loopHomeErr) }
    $script:loopHomeInit = $true
    $userHome = if (-not [string]::IsNullOrEmpty($env:USERPROFILE)) { $env:USERPROFILE } else { $env:HOME }
    $rawHome = [string]$env:XXN_LOOP_HOME
    if ([string]::IsNullOrEmpty($rawHome)) {
        if ([string]::IsNullOrEmpty($userHome)) { $script:loopHomeErr = "HOME unset"; return $false }
        $rawHome = Join-Path $userHome ".xxn-loop"
    } elseif ($rawHome -ceq "~") { $rawHome = $userHome }
    elseif ($rawHome.StartsWith("~/") -or $rawHome.StartsWith("~\")) { $rawHome = Join-Path $userHome $rawHome.Substring(2) }
    if ([string]::IsNullOrEmpty($rawHome)) { $script:loopHomeErr = "empty loop home"; return $false }
    $homeItem = Get-Item -LiteralPath $rawHome -Force -ErrorAction SilentlyContinue
    if ($null -ne $homeItem -and (-not (Test-Path -LiteralPath $rawHome))) { $script:loopHomeErr = "dangling XXN_LOOP_HOME"; return $false }
    if (Test-Path -LiteralPath $rawHome) {
        $script:loopHomeReal = Normalize-PhysicalDir $rawHome
        if ($null -eq $script:loopHomeReal) { $script:loopHomeErr = "cannot resolve XXN_LOOP_HOME"; return $false }
    }
    return $true
}

function Test-DirClean {
    param([string]$RawDir)
    $script:dirFailReason = $null
    if (-not (Resolve-LoopHome)) { $script:dirFailReason = $script:loopHomeErr; return $false }
    $d = Normalize-PhysicalDir $RawDir
    if ($null -eq $d -or (-not (Test-Path -LiteralPath $d -PathType Container))) { $script:dirFailReason = "cannot resolve dir"; return $false }
    if ($null -ne $script:loopHomeReal) {
        $lh = $script:loopHomeReal; $lhTrim = $lh.TrimEnd('\', '/')
        $sep = [System.IO.Path]::DirectorySeparatorChar; $altSep = [System.IO.Path]::AltDirectorySeparatorChar
        if ([string]::Equals($d, $lh, $pathCmp) -or $d.StartsWith($lhTrim + $sep, $pathCmp) -or $d.StartsWith($lhTrim + $altSep, $pathCmp)) {
            $script:dirFailReason = "inside Loop home"; return $false
        }
    }
    $cur = $d
    while (-not [string]::IsNullOrEmpty($cur)) {
        $dg = Join-Path $cur ".git"
        $dgItem = Get-Item -LiteralPath $dg -Force -ErrorAction SilentlyContinue
        if ($null -ne $dgItem -and (-not $dgItem.PSIsContainer) -and (-not (Test-Path -LiteralPath $dg -PathType Container))) {
            $line = $null
            try { $sr = New-Object System.IO.StreamReader($dg, $utf8NoBom, $true); try { $line = $sr.ReadLine() } finally { $sr.Dispose() } }
            catch { $script:dirFailReason = "unreadable .git file"; return $false }
            if ($null -eq $line) { $script:dirFailReason = "empty .git file"; return $false }
            $line = $line.TrimStart([char]0xFEFF).Trim()
            if (-not $line.StartsWith("gitdir:", [System.StringComparison]::Ordinal)) { $script:dirFailReason = "invalid .git gitdir"; return $false }
            $gd = $line.Substring(7).Trim()
            if ([string]::IsNullOrEmpty($gd) -or $gd -match '^[A-Za-z]:(?![\\/])') { $script:dirFailReason = "invalid .git gitdir"; return $false }
            $gdIn = Strip-WinExtPrefix $gd
            if (-not [System.IO.Path]::IsPathRooted($gdIn)) { $gdIn = Join-Path $cur $gdIn }
            $gdReal = Normalize-PhysicalDir $gdIn
            if ($null -eq $gdReal -or (-not (Test-Path -LiteralPath $gdReal -PathType Container))) { $script:dirFailReason = "unresolvable .git gitdir"; return $false }
            $mp = Join-Path $gdReal "xxn-loop.json"
            if ((Test-Path -LiteralPath $mp) -or ($null -ne (Get-Item -LiteralPath $mp -Force -ErrorAction SilentlyContinue))) {
                $script:dirFailReason = "claimed worktree marker"; return $false
            }
        }
        $parent = Split-Path -Parent $cur
        if ([string]::IsNullOrEmpty($parent) -or $parent -ceq $cur) { break }
        $cur = $parent
    }
    return $true
}

function Read-BoundedStdin {
    param([double]$TimeoutSec)
    if ($null -ne $script:stdinInfo) { return $script:stdinInfo }
    $res = @{ Bytes = [byte[]]@(); Over = $false; TimedOut = $false; Stream = $null }
    $isRedir = $true; try { $isRedir = [Console]::IsInputRedirected } catch { $isRedir = $true }
    if (-not $isRedir) { $script:stdinInfo = $res; return $res }
    $inStream = [Console]::OpenStandardInput(); $res.Stream = $inStream
    $ms = New-Object System.IO.MemoryStream; $buf = New-Object byte[] 4096
    $toMs = [int][Math]::Ceiling($TimeoutSec * 1000.0); if ($toMs -lt 50) { $toMs = 50 }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($ms.Length -lt 65537) {
        $remMs = $toMs - [int]$sw.ElapsedMilliseconds
        if ($remMs -le 0) { $res.TimedOut = $true; break }
        $want = [int][Math]::Min($buf.Length, 65537 - $ms.Length)
        try {
            $t = $inStream.ReadAsync($buf, 0, $want)
            if (-not $t.Wait($remMs)) { $res.TimedOut = $true; break }
            $n = $t.Result
        } catch { break }
        if ($n -le 0) { break }
        $ms.Write($buf, 0, $n)
    }
    $res.Bytes = $ms.ToArray(); $res.Over = ($res.Bytes.Length -gt 65536); $ms.Dispose()
    $script:stdinInfo = $res; return $res
}

function Get-ExactProp {
    param($Obj, [string]$Name)
    if ($null -eq $Obj -or (-not ($Obj -is [System.Management.Automation.PSCustomObject]))) { return $null }
    foreach ($p in $Obj.PSObject.Properties) { if ($p.Name -ceq $Name) { return $p } }
    return $null
}

function Inspect-DirCandidate {
    param($Val, [bool]$MarkManaged)
    if (-not ($Val -is [string]) -or [string]::IsNullOrWhiteSpace($Val) -or ($Val -cne $Val.Trim())) { $script:needPy = $true; return }
    foreach ($ch in $Val.ToCharArray()) { if ([int]$ch -lt 32 -or [int]$ch -eq 127) { $script:needPy = $true; return } }
    $clean = Strip-WinExtPrefix $Val
    $isAbs = if ($isWinHost) { ($clean -match '^[A-Za-z]:[\\/]' -or $clean -match '^\\\\(?![?.][\\/])') } else { $clean.StartsWith("/") }
    if (-not $isAbs -or (-not (Test-Path -LiteralPath $clean -PathType Container))) { $script:needPy = $true; return }
    if (-not (Test-DirClean $Val)) { $script:needPy = $true; if ($MarkManaged) { $script:payloadManaged = $true } }
}

# 1. Inspect flags (preserving $scriptArgs untouched for pass-through).
$reqProto = "auto"; $protoErr = $null; $hasJson = $false; $hasStdinJson = $false
$hasShell = $false; $hasSessionRoot = $false; $hasRequireSr = $false
$hasPrintPaths = $false; $hasCmdArgs = $false; $afterDdash = $false; $cmdStartIdx = -1
$ord = [System.StringComparison]::Ordinal

$i = 0
while ($i -lt $scriptArgs.Count) {
    $a = [string]$scriptArgs[$i]
    if ($afterDdash) { $hasCmdArgs = $true; break }
    if ($a -ceq "--") { $afterDdash = $true; $i++; continue }
    if ($a -ceq "--protocol") {
        if ($i + 1 -lt $scriptArgs.Count) { $reqProto = [string]$scriptArgs[$i + 1]; $i += 2; continue }
        $protoErr = "missing value for --protocol"; break
    }
    if ($a.StartsWith("--protocol=", $ord)) { $reqProto = $a.Substring(11); $i++; continue }
    if ($a -ceq "--shell") { $hasShell = $true; $i += 2; continue }
    if ($a.StartsWith("--shell=", $ord)) { $hasShell = $true; $i++; continue }
    if ($a -ceq "--session-root") { $hasSessionRoot = $true; $i += 2; continue }
    if ($a.StartsWith("--session-root=", $ord)) { $hasSessionRoot = $true; $i++; continue }
    if ($a -ceq "--require-session-root") { $hasRequireSr = $true; $i++; continue }
    if ($a -ceq "--config" -or $a -ceq "--store") { $i += 2; continue }
    if ($a.StartsWith("--config=", $ord) -or $a.StartsWith("--store=", $ord)) { $i++; continue }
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

$hookTimeoutSec = 8.0
$timeoutInvalid = $false
if (Has-EnvKey "XXN_LOOP_GUARD_TIMEOUT_SECONDS") {
    $parsedTo = Parse-TimeoutSeconds ([string]$env:XXN_LOOP_GUARD_TIMEOUT_SECONDS)
    if ($null -eq $parsedTo) { $timeoutInvalid = $true } else { $hookTimeoutSec = $parsedTo }
}

$useStdin = $false
$useEnvCmd = $false
if (-not $hasPrintPaths -and -not $hasCmdArgs -and -not $afterDdash) {
    if ($hasStdinJson) { $useStdin = $true }
    elseif (-not [string]::IsNullOrEmpty($env:XXN_LOOP_GUARD_COMMAND)) { $useEnvCmd = $true }
    else { $useStdin = $true }
}

function Resolve-FallbackProto {
    param([bool]$NoStdin)
    if ($reqProto -cne "auto") { return $reqProto }
    if ($hasJson -or (-not $useStdin)) { return "cli" }
    if ((-not $NoStdin) -and $null -eq $script:stdinInfo) { [void](Read-BoundedStdin $hookTimeoutSec) }
    $raw = if ($null -ne $script:stdinInfo -and $script:stdinInfo.Bytes.Length -gt 0) { $utf8NoBom.GetString($script:stdinInfo.Bytes) } else { "" }
    foreach ($m in @('"toolCall"', '"hookEventName"', '"conversationId"', '"workspacePaths"', '"CommandLine"')) { if ($raw.IndexOf($m, $ord) -ge 0) { return "decision-json" } }
    return "exit-code"
}
function Inspect-PayloadObject {
    param($Obj)
    $tcArgsDj = $false; $hasExplicitCwd = $false
    $pSr = Get-ExactProp $Obj "session_root"
    if ($null -ne $pSr) { $script:needPy = $true; if ($null -ne $pSr.Value -and (-not ($pSr.Value -is [string] -and [string]::IsNullOrWhiteSpace($pSr.Value)))) { $script:payloadManaged = $true; $script:dirFailReason = "stdin session_root" } }
    foreach ($k in @("cwd", "Cwd")) { $p = Get-ExactProp $Obj $k; if ($null -ne $p -and $null -ne $p.Value) { $hasExplicitCwd = $true; Inspect-DirCandidate $p.Value $true } }
    foreach ($cName in @("tool_input", "toolCall")) {
        $pc = Get-ExactProp $Obj $cName; if ($null -eq $pc -or $null -eq $pc.Value) { continue }
        $sub = $pc.Value
        if ($cName -ceq "toolCall") {
            if (-not ($sub -is [System.Management.Automation.PSCustomObject])) { $script:needPy = $true; continue }
            $pa = Get-ExactProp $sub "args"; if ($null -eq $pa -or $null -eq $pa.Value) { continue }; $sub = $pa.Value
        }
        if ($sub -is [string]) { try { $sub = $sub | ConvertFrom-Json -ErrorAction Stop } catch { $script:needPy = $true; continue } }
        if (-not ($sub -is [System.Management.Automation.PSCustomObject])) { $script:needPy = $true; continue }
        if ($cName -ceq "toolCall" -and (($null -ne (Get-ExactProp $sub "CommandLine")) -or ($null -ne (Get-ExactProp $sub "Cwd")))) { $tcArgsDj = $true }
        foreach ($k in @("cwd", "Cwd")) { $p = Get-ExactProp $sub $k; if ($null -ne $p -and $null -ne $p.Value) { $hasExplicitCwd = $true; Inspect-DirCandidate $p.Value $true } }
    }
    $pWp = Get-ExactProp $Obj "workspacePaths"
    if ($null -ne $pWp -and $null -ne $pWp.Value) {
        if ($pWp.Value -is [string] -or $pWp.Value -is [System.Management.Automation.PSCustomObject] -or (-not ($pWp.Value -is [System.Collections.IEnumerable]))) { $script:needPy = $true }
        else { foreach ($wp in @($pWp.Value)) { Inspect-DirCandidate $wp (-not $hasExplicitCwd) } }
    }
    return $tcArgsDj
}
function Inspect-RawPayloadPrefix {
    param([byte[]]$Bytes, [bool]$IsOver)
    if ($null -eq $Bytes -or $Bytes.Length -eq 0 -or ([Array]::IndexOf($Bytes, [byte]0) -ge 0)) { return }
    $raw = $utf8NoBom.GetString($Bytes).TrimStart([char]0xFEFF); if ([string]::IsNullOrWhiteSpace($raw)) { return }
    if (-not $IsOver) { try { $o = $raw | ConvertFrom-Json -ErrorAction Stop; if ($o -is [System.Management.Automation.PSCustomObject]) { [void](Inspect-PayloadObject $o); return } } catch {} }
    if ($raw.IndexOf('"session_root"', $ord) -ge 0) { $script:payloadManaged = $true; $script:dirFailReason = "stdin session_root" }
    foreach ($m in [regex]::Matches($raw, '"(?:cwd|Cwd)"\s*:\s*"((?:[^"\\]|\\.)*)"')) { try { $val = ('"' + $m.Groups[1].Value + '"') | ConvertFrom-Json -ErrorAction Stop; Inspect-DirCandidate $val $true } catch {} }
}
function Fallback-Decide {
    param([string]$Reason, [bool]$NoStdin = $false)
    if ($useStdin -and (-not $NoStdin) -and $null -eq $script:stdinInfo) { [void](Read-BoundedStdin $hookTimeoutSec) }
    if ((-not $script:payloadManaged) -and $null -ne $script:stdinInfo -and $script:stdinInfo.Bytes.Length -gt 0) { Inspect-RawPayloadPrefix $script:stdinInfo.Bytes ([bool]$script:stdinInfo.Over) }
    $fbProto = Resolve-FallbackProto $true
    if ($hasSessionRoot -or $hasRequireSr -or (Has-EnvKey "XXN_LOOP_SESSION_ROOT")) { Emit-FailClosed $fbProto ($Reason + " (explicit session root)") }
    if (-not $script:pwdChecked) { $script:pwdChecked = $true; if (-not (Test-DirClean $PWD.Path)) { $script:pwdManaged = $true } }
    if ($script:pwdManaged -or $script:payloadManaged) { Emit-FailClosed $fbProto ($Reason + " (" + $(if ($script:dirFailReason) { $script:dirFailReason } else { "managed workspace" }) + ")") }
    Emit-Allow $fbProto
}
function Invoke-FastPath {
    $script:pwdChecked = $true; if (-not (Test-DirClean $PWD.Path)) { $script:pwdManaged = $true; return }
    $si = Read-BoundedStdin $hookTimeoutSec
    if ($si.Over -or ([Array]::IndexOf($si.Bytes, [byte]0) -ge 0)) { if ($si.TimedOut) { Fallback-Decide "stdin timed out" $true }; return }
    $rawText = $utf8NoBom.GetString($si.Bytes).TrimStart([char]0xFEFF)
    if ([string]::IsNullOrWhiteSpace($rawText)) { if ($si.TimedOut) { Emit-Allow (Resolve-FallbackProto $true) }; return }
    try { $obj = $rawText | ConvertFrom-Json -ErrorAction Stop } catch { if ($si.TimedOut) { Emit-Allow (Resolve-FallbackProto $true) }; return }
    if ($null -eq $obj -or (-not ($obj -is [System.Management.Automation.PSCustomObject]))) { if ($si.TimedOut) { Emit-Allow (Resolve-FallbackProto $true) }; return }
    $tcArgsDj = Inspect-PayloadObject $obj
    if ($si.TimedOut) {
        if ($script:payloadManaged) { Fallback-Decide ("stdin timed out (" + $hookTimeoutSec.ToString([System.Globalization.CultureInfo]::InvariantCulture) + "s)") $true }
        Emit-Allow (Resolve-FallbackProto $true)
    }
    if ($script:needPy -or $script:payloadManaged) { return }
    $proto = $reqProto
    if ($proto -ceq "auto") {
        if ($hasJson) { $proto = "cli" }
        elseif ($tcArgsDj -or ($null -ne (Get-ExactProp $obj "toolCall")) -or ($null -ne (Get-ExactProp $obj "hookEventName")) -or ($null -ne (Get-ExactProp $obj "conversationId")) -or ($null -ne (Get-ExactProp $obj "workspacePaths"))) { $proto = "decision-json" }
        elseif (($null -ne (Get-ExactProp $obj "hook_event_name")) -or ($null -ne (Get-ExactProp $obj "tool_name"))) { $proto = "exit-code" }
        else { $proto = "cli" }
    }
    Emit-Allow $proto
}

if ($timeoutInvalid) {
    Fallback-Decide "invalid XXN_LOOP_GUARD_TIMEOUT_SECONDS" $false
}

# 2. Fast-path: (1) pwd -> (2) bounded stdin -> (3) payload dirs, before locating `loop`.
if ($useStdin -and (-not $hasPrintPaths) -and (-not $hasSessionRoot) -and (-not $hasRequireSr) -and (-not (Has-EnvKey "XXN_LOOP_SESSION_ROOT"))) {
    Invoke-FastPath
}

# 3. Locate `loop` executable (XXN_LOOP_BIN > PATH > sibling repo .venv).
$loopBin = $null
if (Has-EnvKey "XXN_LOOP_BIN") {
    $cand = [string]$env:XXN_LOOP_BIN
    if (-not [string]::IsNullOrEmpty($cand) -and (Test-Path -LiteralPath $cand -PathType Leaf)) { $loopBin = $cand }
    else { Fallback-Decide "XXN_LOOP_BIN is not executable" $false }
} else {
    $cmd = Get-Command loop -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $cmd -and -not [string]::IsNullOrEmpty($cmd.Source)) { $loopBin = $cmd.Source }
    else {
        $repoRoot = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))
        $venvCand = if ($isWinHost) { Join-Path $repoRoot ".venv\Scripts\loop.exe" } else { Join-Path $repoRoot ".venv/bin/loop" }
        if (Test-Path -LiteralPath $venvCand -PathType Leaf) { $loopBin = $venvCand } else { Fallback-Decide "loop CLI not found" $false }
    }
}

# 4. Build pass-through args and run `loop guard` with outer timeout & buffered streams.
$passArgs = New-Object System.Collections.Generic.List[string]; [void]$passArgs.Add("guard")
if (-not $hasPrintPaths -and -not $hasShell) { [void]$passArgs.Add("--shell"); [void]$passArgs.Add("powershell") }
if ($useStdin -and -not $hasStdinJson) { [void]$passArgs.Add("--stdin-json") }
for ($k = 0; $k -lt $scriptArgs.Count; $k++) {
    if ($k -eq $cmdStartIdx) { [void]$passArgs.Add("--") }
    [void]$passArgs.Add([string]$scriptArgs[$k])
}
if ($useEnvCmd) { [void]$passArgs.Add("--"); [void]$passArgs.Add([string]$env:XXN_LOOP_GUARD_COMMAND) }

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $loopBin
$psi.WorkingDirectory = $PWD.Path
$psi.UseShellExecute = $false
$psi.RedirectStandardInput = $useStdin
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$psi.StandardOutputEncoding = $utf8NoBom
$psi.StandardErrorEncoding = $utf8NoBom
$psi.EnvironmentVariables["XXN_LOOP_GUARD_HARD_DEADLINE"] = "1"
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
    try { $proc.Dispose() } catch {}
    Fallback-Decide ("failed to start loop: " + $_.Exception.Message) $false
}

$timeoutMs = [int][Math]::Ceiling($hookTimeoutSec * 1000.0)
if ($timeoutMs -lt 50) { $timeoutMs = 50 }
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$outTask = $proc.StandardOutput.ReadToEndAsync()
$errTask = $proc.StandardError.ReadToEndAsync()

$stdinClosed = $false; $copyTask = $null; $needTailCopy = $false
if ($useStdin) {
    if ($null -ne $script:stdinInfo) {
        $si = $script:stdinInfo; $needTailCopy = ($si.Over -and $null -ne $si.Stream)
        if ($si.Bytes.Length -gt 0) {
            try { $copyTask = $proc.StandardInput.BaseStream.WriteAsync($si.Bytes, 0, $si.Bytes.Length) } catch { try { $proc.StandardInput.Close() } catch {}; $stdinClosed = $true; $needTailCopy = $false }
        } elseif (-not $needTailCopy) { try { $proc.StandardInput.Close() } catch {}; $stdinClosed = $true }
    } else {
        $isRedir = $true; try { $isRedir = [Console]::IsInputRedirected } catch { $isRedir = $true }
        if ($isRedir) { try { $copyTask = [Console]::OpenStandardInput().CopyToAsync($proc.StandardInput.BaseStream) } catch { try { $proc.StandardInput.Close() } catch {}; $stdinClosed = $true } }
        else { try { $proc.StandardInput.Close() } catch {}; $stdinClosed = $true }
    }
}

$exited = $false
while ($true) {
    if ($null -ne $copyTask -and (-not $stdinClosed) -and $copyTask.IsCompleted) {
        if ($needTailCopy) {
            $needTailCopy = $false
            try { $copyTask = $script:stdinInfo.Stream.CopyToAsync($proc.StandardInput.BaseStream) } catch { try { $proc.StandardInput.Close() } catch {}; $stdinClosed = $true }
        } else {
            try { $proc.StandardInput.Flush() } catch {}
            try { $proc.StandardInput.Close() } catch {}
            $stdinClosed = $true
        }
    }
    $remMs = $timeoutMs - [int]$sw.ElapsedMilliseconds
    if ($remMs -le 0) { break }
    $sliceMs = if ($remMs -lt 25) { $remMs } else { 25 }
    if ($proc.WaitForExit($sliceMs)) { $exited = $true; break }
}

if (-not $exited) {
    if ($useStdin -and (-not $stdinClosed)) { try { $proc.StandardInput.Close() } catch {} }
    Stop-ProcessTree $proc
    try { $proc.Dispose() } catch {}
    Fallback-Decide ("loop guard timed out (" + $hookTimeoutSec.ToString([System.Globalization.CultureInfo]::InvariantCulture) + "s)") $true
}

$rc = $proc.ExitCode
$outText = ""
$errText = ""
try { if ($outTask.Wait(1000)) { $outText = [string]$outTask.Result } } catch {}
try { if ($errTask.Wait(1000)) { $errText = [string]$errTask.Result } } catch {}
try { $proc.Dispose() } catch {}

if ($reqProto -ceq "decision-json") {
    if ($rc -eq 0 -and (Test-ValidDecisionJson $outText)) {
        Write-Utf8Raw $true $errText
        Write-Utf8Line $false ($outText.TrimEnd("`r", "`n"))
        exit 0
    }
    Fallback-Decide ("loop guard failed (rc=" + $rc + ")") $true
}
if ($reqProto -ceq "exit-code") {
    if ($rc -eq 0) { exit 0 }
    if ($rc -eq 2) { Write-Utf8Raw $true $errText; exit 2 }
    Fallback-Decide ("loop guard exited unexpectedly (rc=" + $rc + ")") $true
}
if ($rc -eq 0 -or $rc -eq 2) {
    Write-Utf8Raw $false $outText
    Write-Utf8Raw $true $errText
    exit $rc
}
Fallback-Decide ("loop guard exited unexpectedly (rc=" + $rc + ")") $true
