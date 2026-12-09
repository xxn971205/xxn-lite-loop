# 5.10 Thin Windows PowerShell / pwsh guard hook for xxn-lite-loop.
# Compatible with Windows PowerShell 5.1 and PowerShell 7 (pwsh).
# Intentionally omits top-level `param(...)` so caller flags such as `-f`,
# `-Method`, or `-Command` are never hijacked by PowerShell parameter binding.

$scriptArgs = @($args)

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding = $utf8NoBom
try { [Console]::InputEncoding = $utf8NoBom } catch {}
try { [Console]::OutputEncoding = $utf8NoBom } catch {}

$isWinHost = ([System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT)
$isCaseInsensitiveHost = $isWinHost
if (-not $isWinHost) {
    try {
        $isCaseInsensitiveHost = [System.Runtime.InteropServices.RuntimeInformation]::IsOSPlatform(
            [System.Runtime.InteropServices.OSPlatform]::OSX
        )
    } catch {
        $isCaseInsensitiveHost = $false
    }
}

function Decode-U {
    param([string]$Text)
    return [System.Text.RegularExpressions.Regex]::Unescape($Text)
}

$script:hookProtocol = "auto"
$script:failProtocol = "exit-code"
$script:decisionJsonFallback = '{"decision":"deny","reason":"LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"}'

function Write-Utf8Stdout {
    param([string]$Message)
    try {
        $bytes = $utf8NoBom.GetBytes($Message + "`n")
        $outStream = [Console]::OpenStandardOutput()
        $outStream.Write($bytes, 0, $bytes.Length)
        $outStream.Flush()
    } catch {
        try { [Console]::Out.WriteLine($Message) } catch {}
    }
}

function Write-Utf8Stderr {
    param([string]$Message)
    try {
        $bytes = $utf8NoBom.GetBytes($Message + "`n")
        $errStream = [Console]::OpenStandardError()
        $errStream.Write($bytes, 0, $bytes.Length)
        $errStream.Flush()
    } catch {
        try { [Console]::Error.WriteLine($Message) } catch {}
    }
}

function Fail-Closed {
    param([string]$Reason)
    Write-Utf8Stderr ("LOOP GUARD FAIL-CLOSED: " + $Reason)
    if ($script:failProtocol -ceq "decision-json") {
        Write-Utf8Stdout $script:decisionJsonFallback
        exit 0
    }
    exit 2
}

function Test-ValidProtocol {
    param([string]$Value)
    return ($Value -cin @("auto", "cli", "exit-code", "decision-json") -and $Value -ceq $Value.ToLowerInvariant())
}

function Parse-TimeoutSeconds {
    param([string]$Raw)
    if ([string]::IsNullOrEmpty($Raw) -or ($Raw -cne $Raw.Trim())) { return $null }
    $val = 0.0
    $ok = [double]::TryParse(
        $Raw,
        [System.Globalization.NumberStyles]::Float,
        [System.Globalization.CultureInfo]::InvariantCulture,
        [ref]$val
    )
    if (-not $ok -or [double]::IsNaN($val) -or [double]::IsInfinity($val) -or $val -le 0.0) {
        return $null
    }
    return $val
}

function Test-ValidDecisionJson {
    param([string]$RawText)
    if ($null -eq $RawText) { return $false }
    $trimmed = $RawText.TrimEnd("`r", "`n")
    if ([string]::IsNullOrEmpty($trimmed)) { return $false }
    if ($trimmed.IndexOf("`n") -ge 0 -or $trimmed.IndexOf("`r") -ge 0) { return $false }
    try {
        $obj = $trimmed | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return $false
    }
    if ($null -eq $obj -or (-not ($obj -is [System.Management.Automation.PSCustomObject]))) {
        return $false
    }
    $props = @($obj.PSObject.Properties | ForEach-Object { $_.Name })
    if ($props.Count -eq 1 -and $props[0] -ceq "decision") {
        return (($obj.decision -is [string]) -and ($obj.decision -ceq "allow"))
    }
    if ($props.Count -eq 2) {
        $hasDecision = ($props -ccontains "decision")
        $hasReason = ($props -ccontains "reason")
        if ($hasDecision -and $hasReason) {
            return (($obj.decision -is [string]) -and ($obj.decision -ceq "deny") -and ($obj.reason -is [string]))
        }
    }
    return $false
}

function Stop-ProcessTree {
    param([System.Diagnostics.Process]$Proc)
    if ($null -eq $Proc) { return }
    try {
        if ($Proc.HasExited) { return }
    } catch {
        return
    }
    $killed = $false
    try {
        $Proc.Kill($true)
        $killed = $true
    } catch {}
    if (-not $killed) {
        if ($isWinHost) {
            try {
                $tkPsi = New-Object System.Diagnostics.ProcessStartInfo
                $tkPsi.FileName = "taskkill.exe"
                $tkPsi.Arguments = ("/PID " + $Proc.Id + " /T /F")
                $tkPsi.UseShellExecute = $false
                $tkPsi.CreateNoWindow = $true
                $tkPsi.RedirectStandardOutput = $true
                $tkPsi.RedirectStandardError = $true
                $tk = [System.Diagnostics.Process]::Start($tkPsi)
                if ($null -ne $tk) {
                    [void]$tk.WaitForExit(2000)
                    $tk.Dispose()
                }
            } catch {}
        }
        try {
            if (-not $Proc.HasExited) { $Proc.Kill() }
        } catch {}
    }
    try { [void]$Proc.WaitForExit(1000) } catch {}
}

function Read-SniffStdinForDecisionJson {
    try {
        $inStream = [Console]::OpenStandardInput()
        $buf = New-Object byte[] 65536
        $total = 0
        while ($total -lt $buf.Length) {
            $n = $inStream.Read($buf, $total, $buf.Length - $total)
            if ($n -le 0) { break }
            $total += $n
        }
        if ($total -le 0) { return $false }
        $text = $utf8NoBom.GetString($buf, 0, $total)
        foreach ($marker in @('"toolCall"', '"hookEventName"', '"conversationId"', '"workspacePaths"', '"CommandLine"')) {
            if ($text.Contains($marker)) { return $true }
        }
        return $false
    } catch {
        return $false
    }
}

function Get-EnvEntry {
    param([string]$Name)
    if (Test-Path ("Env:" + $Name)) {
        $item = Get-Item ("Env:" + $Name) -ErrorAction SilentlyContinue
        if ($null -ne $item) {
            $val = [string]$item.Value
            return @($true, $val)
        }
    }
    try {
        $allEnv = [System.Environment]::GetEnvironmentVariables()
        $cmp = if ($isWinHost) { [System.StringComparison]::OrdinalIgnoreCase } else { [System.StringComparison]::Ordinal }
        foreach ($entry in $allEnv.GetEnumerator()) {
            if ([string]::Equals([string]$entry.Key, $Name, $cmp)) {
                $val = [string]$entry.Value
                return @($true, $val)
            }
        }
    } catch {}
    return @($false, $null)
}

function Test-HasOuterWhitespace {
    param([string]$Value)
    if ([string]::IsNullOrEmpty($Value)) { return $true }
    $trimmed = $Value.Trim()
    if ($trimmed.Length -eq 0) { return $true }
    return ($Value -cne $trimmed)
}

function Format-WinArgv {
    param([System.Collections.Generic.List[string]]$ArgList)
    $parts = New-Object System.Collections.Generic.List[string]
    foreach ($a in $ArgList) {
        if ($null -eq $a -or $a.Length -eq 0) {
            $parts.Add('""')
            continue
        }
        if ($a -notmatch '[\s"]') {
            $parts.Add($a)
            continue
        }
        $sb = New-Object System.Text.StringBuilder
        [void]$sb.Append([char]'"')
        $bs = 0
        for ($i = 0; $i -lt $a.Length; $i++) {
            $ch = $a[$i]
            if ($ch -eq [char]'\') {
                $bs++
            } elseif ($ch -eq [char]'"') {
                if ($bs -gt 0) {
                    [void]$sb.Append([char]'\', $bs * 2)
                    $bs = 0
                }
                [void]$sb.Append('\"')
            } else {
                if ($bs -gt 0) {
                    [void]$sb.Append([char]'\', $bs)
                    $bs = 0
                }
                [void]$sb.Append($ch)
            }
        }
        if ($bs -gt 0) {
            [void]$sb.Append([char]'\', $bs * 2)
        }
        [void]$sb.Append([char]'"')
        $parts.Add($sb.ToString())
    }
    return ($parts -join ' ')
}

function Test-XxnLiteLoopPyproject {
    param([string]$DirPath)
    if ([string]::IsNullOrEmpty($DirPath)) { return $false }
    try {
        $toml = Join-Path $DirPath "pyproject.toml"
        if (-not [System.IO.File]::Exists($toml)) { return $false }
        $cliPy = Join-Path (Join-Path (Join-Path $DirPath "src") "xxn_lite_loop") "cli.py"
        if (-not [System.IO.File]::Exists($cliPy)) { return $false }

        $lines = [System.IO.File]::ReadAllLines($toml, $utf8NoBom)
        $inProject = $false
        $mlQuote = ""

        foreach ($rawLine in $lines) {
            $len = $rawLine.Length
            $i = 0
            $startedInMl = ($mlQuote.Length -gt 0)
            $codeSb = New-Object System.Text.StringBuilder

            while ($i -lt $len) {
                if ($mlQuote -ceq '"""') {
                    if ($rawLine[$i] -eq [char]'\') {
                        $i += 2
                        continue
                    }
                    if (($i + 2) -lt $len -and $rawLine.Substring($i, 3) -ceq '"""') {
                        $i += 3
                        while ($i -lt $len -and $rawLine[$i] -eq [char]'"') { $i++ }
                        $mlQuote = ""
                        continue
                    }
                    $i++
                    continue
                }
                if ($mlQuote -ceq "'''") {
                    if (($i + 2) -lt $len -and $rawLine.Substring($i, 3) -ceq "'''") {
                        $i += 3
                        while ($i -lt $len -and $rawLine[$i] -eq [char]"'") { $i++ }
                        $mlQuote = ""
                        continue
                    }
                    $i++
                    continue
                }

                $ch = $rawLine[$i]
                if ($ch -eq [char]'#') {
                    break
                }
                if (($i + 2) -lt $len -and $rawLine.Substring($i, 3) -ceq '"""') {
                    $mlQuote = '"""'
                    [void]$codeSb.Append('"""')
                    $i += 3
                    continue
                }
                if (($i + 2) -lt $len -and $rawLine.Substring($i, 3) -ceq "'''") {
                    $mlQuote = "'''"
                    [void]$codeSb.Append("'''")
                    $i += 3
                    continue
                }
                if ($ch -eq [char]'"') {
                    [void]$codeSb.Append($ch)
                    $i++
                    while ($i -lt $len) {
                        $sc = $rawLine[$i]
                        [void]$codeSb.Append($sc)
                        if ($sc -eq [char]'\' -and ($i + 1) -lt $len) {
                            $i++
                            [void]$codeSb.Append($rawLine[$i])
                            $i++
                            continue
                        }
                        $i++
                        if ($sc -eq [char]'"') { break }
                    }
                    continue
                }
                if ($ch -eq [char]"'") {
                    [void]$codeSb.Append($ch)
                    $i++
                    while ($i -lt $len) {
                        $sc = $rawLine[$i]
                        [void]$codeSb.Append($sc)
                        $i++
                        if ($sc -eq [char]"'") { break }
                    }
                    continue
                }
                [void]$codeSb.Append($ch)
                $i++
            }

            if ($startedInMl) { continue }
            $line = $codeSb.ToString().Trim()
            if ($line.Length -eq 0) { continue }
            if ($line.StartsWith("[", [System.StringComparison]::Ordinal) -and $line.EndsWith("]", [System.StringComparison]::Ordinal)) {
                $inProject = ($line -cmatch '^\[\s*project\s*\]$')
                continue
            }
            if ($inProject -and ($line -cmatch '^name\s*=\s*(?:"xxn-lite-loop"|''xxn-lite-loop'')$')) {
                return $true
            }
        }
        return $false
    } catch {
        return $false
    }
}

function Ensure-WinPathNative {
    if (-not ("XxnLoopPathNative" -as [type])) {
        $csCode = @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class XxnLoopPathNative {
    private static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);
    private const uint FILE_SHARE_READ = 0x00000001;
    private const uint FILE_SHARE_WRITE = 0x00000002;
    private const uint FILE_SHARE_DELETE = 0x00000004;
    private const uint OPEN_EXISTING = 3;
    private const uint FILE_FLAG_BACKUP_SEMANTICS = 0x02000000;
    private const uint VOLUME_NAME_DOS = 0x0;
    private const uint INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF;
    private const uint FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400;

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateFileW(
        string lpFileName,
        uint dwDesiredAccess,
        uint dwShareMode,
        IntPtr lpSecurityAttributes,
        uint dwCreationDisposition,
        uint dwFlagsAndAttributes,
        IntPtr hTemplateFile
    );

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern uint GetFinalPathNameByHandleW(
        IntPtr hFile,
        StringBuilder lpszFilePath,
        uint cchFilePath,
        uint dwFlags
    );

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CloseHandle(IntPtr hObject);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern uint GetFileAttributesW(string lpFileName);

    public static bool IsReparsePoint(string extendedPath) {
        uint attrs = GetFileAttributesW(extendedPath);
        return attrs != INVALID_FILE_ATTRIBUTES && (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
    }

    public static string TryGetFinalPath(string extendedPath) {
        IntPtr handle = CreateFileW(
            extendedPath,
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            IntPtr.Zero,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
            IntPtr.Zero
        );
        if (handle == INVALID_HANDLE_VALUE || handle == IntPtr.Zero) {
            return null;
        }
        try {
            uint needed = GetFinalPathNameByHandleW(handle, null, 0, VOLUME_NAME_DOS);
            if (needed == 0) {
                return null;
            }
            StringBuilder sb = new StringBuilder((int)needed + 2);
            uint written = GetFinalPathNameByHandleW(handle, sb, (uint)sb.Capacity, VOLUME_NAME_DOS);
            if (written == 0 || written >= sb.Capacity) {
                return null;
            }
            return sb.ToString(0, (int)written);
        } finally {
            CloseHandle(handle);
        }
    }
}
'@
        Add-Type -TypeDefinition $csCode -ErrorAction Stop | Out-Null
    }
}

function Fold-WinAbsPath {
    param([string]$Raw)
    if (Test-HasOuterWhitespace $Raw) { return $null }
    if ($Raw -match '^(?:\\\\|//)\.[\\/]') { return $null }

    $kind = $null
    $prefix = ""
    $rest = ""

    if ($Raw -match '^\\\\\?\\UNC\\([^\\/]+)[\\/]([^\\/]+)(?:[\\/](.*))?$') {
        $kind = "unc"
        $prefix = "//" + $Matches[1] + "/" + $Matches[2]
        $rest = if ($null -ne $Matches[3]) { $Matches[3] } else { "" }
    } elseif ($Raw -match '^\\\\\?\\([A-Za-z]):[\\/](.*)$') {
        $kind = "drive"
        $prefix = $Matches[1] + ":"
        $rest = $Matches[2]
    } elseif ($Raw -match '^([A-Za-z]):[\\/](.*)$') {
        $kind = "drive"
        $prefix = $Matches[1] + ":"
        $rest = $Matches[2]
    } elseif ($Raw -match '^(?:\\\\|//)(?![?.][\\/])([^\\/]+)[\\/]([^\\/]+)(?:[\\/](.*))?$') {
        $kind = "unc"
        $prefix = "//" + $Matches[1] + "/" + $Matches[2]
        $rest = if ($null -ne $Matches[3]) { $Matches[3] } else { "" }
    } else {
        return $null
    }

    $stack = New-Object System.Collections.Generic.List[string]
    if (-not [string]::IsNullOrEmpty($rest)) {
        foreach ($seg in ($rest -split '[\\/]')) {
            if ([string]::IsNullOrEmpty($seg) -or $seg -ceq ".") { continue }
            if ($seg -ceq "..") {
                if ($stack.Count -gt 0) {
                    $stack.RemoveAt($stack.Count - 1)
                }
            } else {
                $stack.Add($seg)
            }
        }
    }

    if ($kind -ceq "drive") {
        if ($stack.Count -eq 0) { return ($prefix + "/") }
        return ($prefix + "/" + ($stack -join "/"))
    }
    if ($stack.Count -eq 0) { return $prefix }
    return ($prefix + "/" + ($stack -join "/"))
}

function ConvertTo-WinExtendedPath {
    param([string]$NormSlash)
    if ($NormSlash -match '^//([^/]+)/([^/]+)(?:/(.*))?$') {
        $tail = if ($null -ne $Matches[3] -and $Matches[3].Length -gt 0) { "\" + ($Matches[3] -replace '/', '\') } else { "" }
        return ("\\?\UNC\" + $Matches[1] + "\" + $Matches[2] + $tail)
    }
    if ($NormSlash -match '^([A-Za-z]:)/(.*)$') {
        $tail = if ($Matches[2].Length -gt 0) { $Matches[2] -replace '/', '\' } else { "" }
        return ("\\?\" + $Matches[1] + "\" + $tail)
    }
    return $null
}

function Split-WinParentAndLeaf {
    param([string]$NormSlash)
    if ($NormSlash -match '^//([^/]+)/([^/]+)(?:/(.*))?$') {
        if ([string]::IsNullOrEmpty($Matches[3])) { return $null }
        $segs = $Matches[3] -split '/'
        $leaf = $segs[$segs.Length - 1]
        if ($segs.Length -eq 1) {
            $parent = "//" + $Matches[1] + "/" + $Matches[2]
            return @($parent, $leaf)
        }
        $parentRest = ($segs[0..($segs.Length - 2)] -join '/')
        $parent = "//" + $Matches[1] + "/" + $Matches[2] + "/" + $parentRest
        return @($parent, $leaf)
    }
    if ($NormSlash -match '^([A-Za-z]:)/(.*)$') {
        if ([string]::IsNullOrEmpty($Matches[2])) { return $null }
        $segs = $Matches[2] -split '/'
        $leaf = $segs[$segs.Length - 1]
        if ($segs.Length -eq 1) {
            $parent = $Matches[1] + "/"
            return @($parent, $leaf)
        }
        $parentRest = ($segs[0..($segs.Length - 2)] -join '/')
        $parent = $Matches[1] + "/" + $parentRest
        return @($parent, $leaf)
    }
    return $null
}

function Resolve-WinPhysicalNative {
    param([string]$NormSlash)
    Ensure-WinPathNative
    $cur = $NormSlash
    $tail = New-Object System.Collections.Generic.List[string]
    $baseNorm = $null

    while ($true) {
        $ext = ConvertTo-WinExtendedPath $cur
        if ($null -eq $ext) { return $null }
        $final = [XxnLoopPathNative]::TryGetFinalPath($ext)
        if ($null -ne $final) {
            $baseNorm = Fold-WinAbsPath $final
            if ($null -eq $baseNorm) { return $null }
            break
        }
        if ([XxnLoopPathNative]::IsReparsePoint($ext)) {
            return $null
        }
        $split = Split-WinParentAndLeaf $cur
        if ($null -eq $split) {
            $baseNorm = $cur
            break
        }
        $tail.Insert(0, [string]$split[1])
        $cur = [string]$split[0]
    }

    if ($tail.Count -gt 0) {
        $joined = if ($baseNorm.EndsWith("/")) { $baseNorm + ($tail -join "/") } else { $baseNorm + "/" + ($tail -join "/") }
        return (Fold-WinAbsPath $joined)
    }
    return $baseNorm
}

function Resolve-WinPhysicalPath {
    param([string]$Raw)
    $folded = Fold-WinAbsPath $Raw
    if ($null -eq $folded) { return $null }
    $pass1 = Resolve-WinPhysicalNative $folded
    if ($null -eq $pass1) { return $null }
    if ($pass1 -cne $folded) {
        $pass2 = Resolve-WinPhysicalNative $pass1
        if ($null -eq $pass2) { return $null }
        return $pass2
    }
    return $pass1
}

function Fold-PosixAbsPath {
    param([string]$Raw)
    if (Test-HasOuterWhitespace $Raw) { return $null }
    if (-not $Raw.StartsWith("/", [System.StringComparison]::Ordinal)) { return $null }
    if ($Raw -match '^//[.?](?:/|$)') { return $null }

    $stack = New-Object System.Collections.Generic.List[string]
    foreach ($seg in ($Raw.Substring(1) -split '/')) {
        if ([string]::IsNullOrEmpty($seg) -or $seg -ceq ".") { continue }
        if ($seg -ceq "..") {
            if ($stack.Count -gt 0) {
                $stack.RemoveAt($stack.Count - 1)
            }
        } else {
            $stack.Add($seg)
        }
    }
    if ($stack.Count -eq 0) { return "/" }
    return ("/" + ($stack -join "/"))
}

function Resolve-PosixPhysicalPath {
    param([string]$Raw, [int]$Depth = 0)
    if ($Depth -gt 16) { return $null }
    $folded = Fold-PosixAbsPath $Raw
    if ($null -eq $folded) { return $null }
    if ($folded -ceq "/") { return "/" }

    $cur = ""
    $segs = $folded.Substring(1) -split '/'
    for ($i = 0; $i -lt $segs.Length; $i++) {
        $seg = $segs[$i]
        $cand = if ($cur.Length -eq 0) { "/" + $seg } else { $cur + "/" + $seg }
        $di = New-Object System.IO.DirectoryInfo($cand)
        $fi = New-Object System.IO.FileInfo($cand)
        $hasLinkProp = ($null -ne $di.PSObject.Properties['LinkTarget'])
        $linkTarget = $null
        if ($hasLinkProp) {
            if (-not [string]::IsNullOrEmpty($di.LinkTarget)) { $linkTarget = $di.LinkTarget }
            elseif (-not [string]::IsNullOrEmpty($fi.LinkTarget)) { $linkTarget = $fi.LinkTarget }
        }
        if ($null -ne $linkTarget) {
            $resolvedInfo = $null
            try { $resolvedInfo = $di.ResolveLinkTarget($true) } catch {}
            if ($null -eq $resolvedInfo) {
                try { $resolvedInfo = $fi.ResolveLinkTarget($true) } catch {}
            }
            if ($null -eq $resolvedInfo -or (-not $resolvedInfo.Exists)) {
                return $null
            }
            $nextTarget = $resolvedInfo.FullName
            if (-not $nextTarget.StartsWith("/", [System.StringComparison]::Ordinal)) {
                $parentDir = if ($cur.Length -eq 0) { "/" } else { $cur }
                $nextTarget = $parentDir.TrimEnd('/') + "/" + $nextTarget
            }
            $cur = Resolve-PosixPhysicalPath $nextTarget ($Depth + 1)
            if ($null -eq $cur) { return $null }
            if ($cur -ceq "/") { $cur = "" }
        } elseif ($di.Exists -or $fi.Exists) {
            $cur = $cand
        } else {
            $restSegs = $segs[$i..($segs.Length - 1)]
            $joined = if ($cur.Length -eq 0) { "/" + ($restSegs -join "/") } else { $cur + "/" + ($restSegs -join "/") }
            return (Fold-PosixAbsPath $joined)
        }
    }
    if ($cur.Length -eq 0) { return "/" }
    return (Fold-PosixAbsPath $cur)
}

function Resolve-PhysicalPath {
    param([string]$Raw)
    if ($isWinHost) {
        return (Resolve-WinPhysicalPath $Raw)
    }
    return (Resolve-PosixPhysicalPath $Raw)
}

function Test-IsBareRoot {
    param([string]$Norm)
    if ([string]::IsNullOrEmpty($Norm)) { return $true }
    if ($Norm -ceq "/") { return $true }
    if ($Norm -match '^[A-Za-z]:/?$') { return $true }
    if ($Norm -match '^//[^/]+/[^/]+/?$') { return $true }
    return $false
}

function Test-SameOrWithin {
    param([string]$TargetNorm, [string]$RootNorm)
    $t = if ($TargetNorm -ceq "/") { "/" } else { $TargetNorm.TrimEnd('/') }
    $r = if ($RootNorm -ceq "/") { "/" } else { $RootNorm.TrimEnd('/') }
    if ($isCaseInsensitiveHost) {
        $t = $t.ToLowerInvariant()
        $r = $r.ToLowerInvariant()
    }
    if ($t -ceq $r) { return $true }
    return $t.StartsWith($r + "/", [System.StringComparison]::Ordinal)
}

function Resolve-ExpectedLoopHome {
    $rawHome = $null
    $homeEntry = Get-EnvEntry "XXN_LOOP_HOME"
    if ($homeEntry[0]) {
        $rawHome = [string]$homeEntry[1]
        if (Test-HasOuterWhitespace $rawHome) { return $null }
        if ($isWinHost) {
            if ($rawHome -match '^%USERPROFILE%(?:([\\/].*))?$') {
                $restUp = if ($Matches.ContainsKey(1) -and $null -ne $Matches[1]) { $Matches[1] } else { "" }
                $upEntry = Get-EnvEntry "USERPROFILE"
                if (-not $upEntry[0] -or (Test-HasOuterWhitespace ([string]$upEntry[1]))) {
                    return $null
                }
                $sentinel = Fold-WinAbsPath ("C:\__XXN_USERPROFILE__" + $restUp)
                if ($null -eq $sentinel) { return $null }
                $low = $sentinel.ToLowerInvariant()
                $sub = ""
                if ($low -ceq "c:/__xxn_userprofile__") {
                    $sub = ""
                } elseif ($low.StartsWith("c:/__xxn_userprofile__/", [System.StringComparison]::Ordinal)) {
                    $sub = $sentinel.Substring("c:/__xxn_userprofile__/".Length)
                } else {
                    return $null
                }
                $baseUp = Fold-WinAbsPath ([string]$upEntry[1])
                if ($null -eq $baseUp) { return $null }
                $rawHome = if ([string]::IsNullOrEmpty($sub)) { $baseUp } else { $baseUp.TrimEnd('/') + "/" + $sub }
            }
        } else {
            if ($rawHome -ceq "~" -or $rawHome.StartsWith("~/", [System.StringComparison]::Ordinal)) {
                $posixHome = Get-EnvEntry "HOME"
                if (-not $posixHome[0] -or (Test-HasOuterWhitespace ([string]$posixHome[1])) -or (-not ([string]$posixHome[1]).StartsWith("/", [System.StringComparison]::Ordinal))) {
                    return $null
                }
                $hStr = [string]$posixHome[1]
                $rawHome = if ($rawHome -ceq "~") { $hStr } else { $hStr.TrimEnd('/') + "/" + $rawHome.Substring(2) }
            }
        }
    } else {
        if ($isWinHost) {
            $upEntry = Get-EnvEntry "USERPROFILE"
            if (-not $upEntry[0] -or (Test-HasOuterWhitespace ([string]$upEntry[1]))) {
                return $null
            }
            $baseUp = Fold-WinAbsPath ([string]$upEntry[1])
            if ($null -eq $baseUp) { return $null }
            $rawHome = $baseUp.TrimEnd('/') + "/.xxn-loop"
        } else {
            $posixHome = Get-EnvEntry "HOME"
            if (-not $posixHome[0] -or (Test-HasOuterWhitespace ([string]$posixHome[1])) -or (-not ([string]$posixHome[1]).StartsWith("/", [System.StringComparison]::Ordinal))) {
                return $null
            }
            $rawHome = ([string]$posixHome[1]).TrimEnd('/') + "/.xxn-loop"
        }
    }

    $canon = Resolve-PhysicalPath $rawHome
    if ($null -eq $canon -or (Test-IsBareRoot $canon)) { return $null }
    return $canon
}

try {
    # 0. Determine protocol & timeout budget BEFORE parsing remaining options so all errors fail closed per protocol.
    $protoExplicit = $false
    $protoFromCli = $false
    $protoErr = ""
    $protoEnvEntry = Get-EnvEntry "XXN_LOOP_GUARD_PROTOCOL"
    if ($protoEnvEntry[0]) {
        $envProtoVal = [string]$protoEnvEntry[1]
        if (Test-ValidProtocol $envProtoVal) {
            $script:hookProtocol = $envProtoVal
            $protoExplicit = $true
        } else {
            $protoErr = (Decode-U '\u73af\u5883\u53d8\u91cf XXN_LOOP_GUARD_PROTOCOL \u503c\u975e\u6cd5: ') + $envProtoVal
        }
    }

    $argCount = $scriptArgs.Length
    $scanIdx = 0
    while ($scanIdx -lt $argCount) {
        $st = [string]$scriptArgs[$scanIdx]
        if ($st -ceq "--") { break }
        if ($st -ceq "--require-session-root") { $scanIdx++; continue }
        if ($st -ceq "--session-root" -or $st -ceq "--shell") { $scanIdx += 2; continue }
        if ($st.StartsWith("--session-root=", [System.StringComparison]::Ordinal)) {
            $sv = $st.Substring("--session-root=".Length)
            $cons = 1
            if (($scanIdx + 1) -lt $argCount) {
                $nxt = [string]$scriptArgs[$scanIdx + 1]
                if (($nxt.StartsWith("\", [System.StringComparison]::Ordinal) -or $nxt.StartsWith("/", [System.StringComparison]::Ordinal)) -and ($sv -match '^[A-Za-z]:?$')) {
                    $cons = 2
                }
            }
            $scanIdx += $cons
            continue
        }
        if ($st.StartsWith("--shell=", [System.StringComparison]::Ordinal)) { $scanIdx++; continue }
        if ($st -ceq "--protocol") {
            if (($scanIdx + 1) -ge $argCount) {
                $protoErr = Decode-U '\u53c2\u6570 --protocol \u7f3a\u5c11\u503c'
                break
            }
            $pval = [string]$scriptArgs[$scanIdx + 1]
            if (-not (Test-ValidProtocol $pval)) {
                $protoErr = (Decode-U '\u53c2\u6570 --protocol \u503c\u975e\u6cd5: ') + $pval
                break
            }
            if ($protoFromCli -and ($script:hookProtocol -cne $pval)) {
                $protoErr = Decode-U '\u91cd\u590d\u4f20\u5165\u4e86\u4e0d\u4e00\u81f4\u7684 --protocol \u53c2\u6570'
                break
            }
            $script:hookProtocol = $pval
            $protoExplicit = $true
            $protoFromCli = $true
            $protoErr = ""
            $scanIdx += 2
            continue
        }
        if ($st.StartsWith("--protocol=", [System.StringComparison]::Ordinal)) {
            $pval = $st.Substring("--protocol=".Length)
            if (-not (Test-ValidProtocol $pval)) {
                $protoErr = (Decode-U '\u53c2\u6570 --protocol \u503c\u975e\u6cd5: ') + $pval
                break
            }
            if ($protoFromCli -and ($script:hookProtocol -cne $pval)) {
                $protoErr = Decode-U '\u91cd\u590d\u4f20\u5165\u4e86\u4e0d\u4e00\u81f4\u7684 --protocol \u53c2\u6570'
                break
            }
            $script:hookProtocol = $pval
            $protoExplicit = $true
            $protoFromCli = $true
            $protoErr = ""
            $scanIdx++
            continue
        }
        break
    }

    if (($script:hookProtocol -ceq "decision-json") -and [string]::IsNullOrEmpty($protoErr)) {
        $script:failProtocol = "decision-json"
    } else {
        $script:failProtocol = "exit-code"
    }
    if (-not [string]::IsNullOrEmpty($protoErr)) {
        $script:failProtocol = "exit-code"
        Fail-Closed $protoErr
    }

    $hookTimeoutSeconds = 8.0
    $timeoutEnvEntry = Get-EnvEntry "XXN_LOOP_GUARD_TIMEOUT_SECONDS"
    if ($timeoutEnvEntry[0]) {
        $parsedTo = Parse-TimeoutSeconds ([string]$timeoutEnvEntry[1])
        if ($null -eq $parsedTo) {
            Fail-Closed ((Decode-U '\u73af\u5883\u53d8\u91cf XXN_LOOP_GUARD_TIMEOUT_SECONDS \u503c\u975e\u6cd5: ') + [string]$timeoutEnvEntry[1])
        }
        $hookTimeoutSeconds = $parsedTo
    }

    # 1. Manually parse leading hook options from index 0; stop at `--` or first non-hook token.
    $hookShell = "powershell"
    $hasSessionRoot = $false
    $hookSessionRoot = ""
    $requireSessionRoot = $false
    $cmdArgs = New-Object System.Collections.Generic.List[string]

    $idx = 0
    while ($idx -lt $argCount) {
        $tok = [string]$scriptArgs[$idx]
        if ($tok -ceq "--") {
            $idx++
            while ($idx -lt $argCount) {
                $cmdArgs.Add([string]$scriptArgs[$idx])
                $idx++
            }
            break
        }
        if ($tok -ceq "--require-session-root") {
            $requireSessionRoot = $true
            $idx++
            continue
        }
        if ($tok -ceq "--protocol") {
            $idx += 2
            continue
        }
        if ($tok.StartsWith("--protocol=", [System.StringComparison]::Ordinal)) {
            $idx++
            continue
        }
        if ($tok -ceq "--session-root") {
            if (($idx + 1) -ge $argCount) {
                Fail-Closed (Decode-U '\u53c2\u6570 --session-root \u7f3a\u5c11\u76ee\u5f55\u503c')
            }
            $val = [string]$scriptArgs[$idx + 1]
            if (Test-HasOuterWhitespace $val) {
                Fail-Closed (Decode-U '\u53c2\u6570 --session-root \u4e0d\u80fd\u4e3a\u7a7a\u6216\u542b\u9996\u5c3e\u7a7a\u767d')
            }
            if ($hasSessionRoot -and ($hookSessionRoot -cne $val)) {
                Fail-Closed (Decode-U '\u91cd\u590d\u4f20\u5165\u4e86\u4e0d\u4e00\u81f4\u7684 --session-root \u53c2\u6570')
            }
            $hasSessionRoot = $true
            $hookSessionRoot = $val
            $idx += 2
            continue
        }
        if ($tok.StartsWith("--session-root=", [System.StringComparison]::Ordinal)) {
            $val = $tok.Substring("--session-root=".Length)
            $consumed = 1
            if (($idx + 1) -lt $argCount) {
                $nextTok = [string]$scriptArgs[$idx + 1]
                if ($nextTok.StartsWith("\", [System.StringComparison]::Ordinal) -or $nextTok.StartsWith("/", [System.StringComparison]::Ordinal)) {
                    if ($val -match '^[A-Za-z]$') {
                        $val = $val + ":" + $nextTok
                        $consumed = 2
                    } elseif ($val -match '^[A-Za-z]:$') {
                        $val = $val + $nextTok
                        $consumed = 2
                    }
                }
            }
            if (Test-HasOuterWhitespace $val) {
                Fail-Closed (Decode-U '\u53c2\u6570 --session-root \u4e0d\u80fd\u4e3a\u7a7a\u6216\u542b\u9996\u5c3e\u7a7a\u767d')
            }
            if ($hasSessionRoot -and ($hookSessionRoot -cne $val)) {
                Fail-Closed (Decode-U '\u91cd\u590d\u4f20\u5165\u4e86\u4e0d\u4e00\u81f4\u7684 --session-root \u53c2\u6570')
            }
            $hasSessionRoot = $true
            $hookSessionRoot = $val
            $idx += $consumed
            continue
        }
        if ($tok -ceq "--shell") {
            if (($idx + 1) -ge $argCount) {
                Fail-Closed (Decode-U '\u53c2\u6570 --shell \u7f3a\u5c11\u503c')
            }
            $sval = [string]$scriptArgs[$idx + 1]
            if ($sval -cnotin @("auto", "posix", "powershell", "cmd")) {
                Fail-Closed ((Decode-U '\u53c2\u6570 --shell \u503c\u975e\u6cd5: ') + $sval)
            }
            $hookShell = $sval
            $idx += 2
            continue
        }
        if ($tok.StartsWith("--shell=", [System.StringComparison]::Ordinal)) {
            $sval = $tok.Substring("--shell=".Length)
            if ($sval -cnotin @("auto", "posix", "powershell", "cmd")) {
                Fail-Closed ((Decode-U '\u53c2\u6570 --shell \u503c\u975e\u6cd5: ') + $sval)
            }
            $hookShell = $sval
            $idx++
            continue
        }
        while ($idx -lt $argCount) {
            $cmdArgs.Add([string]$scriptArgs[$idx])
            $idx++
        }
        break
    }

    # 2. Classify input forwarding mode (argv > XXN_LOOP_GUARD_COMMAND > stdin-json).
    $inputMode = "stdin"
    $guardCmdEntry = Get-EnvEntry "XXN_LOOP_GUARD_COMMAND"
    if ($cmdArgs.Count -gt 0) {
        $inputMode = "argv"
    } elseif ($guardCmdEntry[0] -and (-not [string]::IsNullOrEmpty([string]$guardCmdEntry[1]))) {
        $inputMode = "env"
    }

    # 3. Locate `loop` executable (XXN_LOOP_BIN > PATH Application loop > scoped uv run).
    $loopMode = "missing"
    $exePath = ""
    $prefixArgs = New-Object System.Collections.Generic.List[string]

    $binEntry = Get-EnvEntry "XXN_LOOP_BIN"
    if ($binEntry[0]) {
        $rawBin = [string]$binEntry[1]
        if ((-not [string]::IsNullOrEmpty($rawBin)) -and [System.IO.File]::Exists($rawBin)) {
            $binExecutable = $true
            if (-not $isWinHost) {
                try {
                    $mode = [System.IO.File]::GetUnixFileMode($rawBin)
                    $binExecutable = (([int]$mode -band 0x49) -ne 0)
                } catch {
                    $binExecutable = $true
                }
            }
            if ($binExecutable) {
                $loopMode = "bin"
                $exePath = [System.IO.Path]::GetFullPath($rawBin)
            }
        }
    } else {
        $loopCmd = Get-Command -Name "loop" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($null -ne $loopCmd -and (-not [string]::IsNullOrEmpty($loopCmd.Source)) -and [System.IO.File]::Exists($loopCmd.Source)) {
            $loopMode = "bin"
            $exePath = $loopCmd.Source
        } else {
            $uvCmd = Get-Command -Name "uv" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($null -ne $uvCmd -and (-not [string]::IsNullOrEmpty($uvCmd.Source)) -and [System.IO.File]::Exists($uvCmd.Source)) {
                $candRoot = $null
                if (-not [string]::IsNullOrEmpty($PSScriptRoot)) {
                    try {
                        $p1 = Split-Path -Parent $PSScriptRoot
                        $p2 = if ($p1) { Split-Path -Parent $p1 } else { $null }
                        $candRoot = if ($p2) { Split-Path -Parent $p2 } else { $null }
                    } catch {
                        $candRoot = $null
                    }
                }
                if ($null -ne $candRoot -and (Test-XxnLiteLoopPyproject $candRoot)) {
                    $loopMode = "uv_project"
                    $exePath = $uvCmd.Source
                    foreach ($a in @("run", "--quiet", "--project", $candRoot, "--no-sync", "loop")) {
                        $prefixArgs.Add($a)
                    }
                } else {
                    $cwdPath = $null
                    try {
                        $loc = Get-Location
                        if ($loc.Provider.Name -ceq "FileSystem") { $cwdPath = $loc.ProviderPath }
                    } catch {}
                    if ($null -ne $cwdPath -and (Test-XxnLiteLoopPyproject $cwdPath)) {
                        $loopMode = "uv_cwd"
                        $exePath = $uvCmd.Source
                        foreach ($a in @("run", "--quiet", "--no-sync", "loop")) {
                            $prefixArgs.Add($a)
                        }
                    }
                }
            }
        }
    }

    # 4. When `loop` is available, delegate via System.Diagnostics.Process with timeout supervision and protocol validation.
    if ($loopMode -cne "missing") {
        $childArgs = New-Object System.Collections.Generic.List[string]
        foreach ($pa in $prefixArgs) { $childArgs.Add($pa) }
        $childArgs.Add("guard")
        $childArgs.Add("--shell")
        $childArgs.Add($hookShell)
        if ($protoExplicit) {
            $childArgs.Add("--protocol")
            $childArgs.Add($script:hookProtocol)
        }
        if ($hasSessionRoot) {
            $childArgs.Add("--session-root")
            $childArgs.Add($hookSessionRoot)
        }
        if ($requireSessionRoot) {
            $childArgs.Add("--require-session-root")
        }
        if ($inputMode -ceq "argv") {
            $childArgs.Add("--")
            foreach ($ca in $cmdArgs) { $childArgs.Add($ca) }
        } elseif ($inputMode -ceq "env") {
            $childArgs.Add("--")
            $childArgs.Add([string]$guardCmdEntry[1])
        } else {
            $childArgs.Add("--stdin-json")
        }

        $allowUvFallback = (
            (($loopMode -ceq "uv_project") -or ($loopMode -ceq "uv_cwd")) `
            -and ($inputMode -cne "stdin") `
            -and (($script:hookProtocol -ceq "auto") -or ($script:hookProtocol -ceq "cli"))
        )
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $exePath
        $psi.UseShellExecute = $false
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.RedirectStandardInput = ($inputMode -ceq "stdin")
        $psi.StandardOutputEncoding = $utf8NoBom
        $psi.StandardErrorEncoding = $utf8NoBom
        $psi.EnvironmentVariables["PYTHONUTF8"] = "1"
        $psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"
        $psi.EnvironmentVariables["XXN_LOOP_GUARD_HARD_DEADLINE"] = "1"
        $psi.EnvironmentVariables["XXN_LOOP_GUARD_TIMEOUT_SECONDS"] = $hookTimeoutSeconds.ToString([System.Globalization.CultureInfo]::InvariantCulture)
        try {
            $curLoc = Get-Location
            if ($null -ne $curLoc -and $curLoc.Provider.Name -ceq "FileSystem") {
                $psi.WorkingDirectory = $curLoc.ProviderPath
            }
        } catch {}

        if ($null -ne $psi.PSObject.Properties["ArgumentList"]) {
            foreach ($argItem in $childArgs) {
                $psi.ArgumentList.Add($argItem)
            }
        } else {
            $psi.Arguments = Format-WinArgv $childArgs
        }

        $proc = New-Object System.Diagnostics.Process
        $proc.StartInfo = $psi
        $uvFallback = $false
        try {
            try {
                if (-not $proc.Start()) {
                    if ($allowUvFallback) {
                        $uvFallback = $true
                    } else {
                        Fail-Closed ((Decode-U '\u6267\u884c loop guard \u5931\u8d25: ') + $exePath)
                    }
                }
            } catch [System.ComponentModel.Win32Exception] {
                if ($allowUvFallback) {
                    $uvFallback = $true
                } else {
                    throw
                }
            } catch [System.InvalidOperationException] {
                if ($allowUvFallback) {
                    $uvFallback = $true
                } else {
                    throw
                }
            }
            if (-not $uvFallback) {
                $outTask = $proc.StandardOutput.ReadToEndAsync()
                $errTask = $proc.StandardError.ReadToEndAsync()
                $timeoutMs = [int][Math]::Ceiling($hookTimeoutSeconds * 1000.0)
                if ($timeoutMs -lt 50) { $timeoutMs = 50 }
                $sw = [System.Diagnostics.Stopwatch]::StartNew()
                $stdinClosed = $false
                $copyTask = $null
                if ($inputMode -ceq "stdin") {
                    try {
                        $inStream = [Console]::OpenStandardInput()
                        $copyTask = $inStream.CopyToAsync($proc.StandardInput.BaseStream)
                        if ($copyTask.Wait([Math]::Min(50, $timeoutMs))) {
                            try { $proc.StandardInput.Flush() } catch {}
                            try { $proc.StandardInput.Close() } catch {}
                            $stdinClosed = $true
                        }
                    } catch {
                        try { $proc.StandardInput.Close() } catch {}
                        $stdinClosed = $true
                    }
                }

                $exited = $false
                while ($true) {
                    if ($null -ne $copyTask -and (-not $stdinClosed) -and $copyTask.IsCompleted) {
                        try { $proc.StandardInput.Flush() } catch {}
                        try { $proc.StandardInput.Close() } catch {}
                        $stdinClosed = $true
                    }
                    $remMs = $timeoutMs - [int]$sw.ElapsedMilliseconds
                    if ($remMs -le 0) { break }
                    $sliceMs = if ($remMs -lt 25) { $remMs } else { 25 }
                    if ($proc.WaitForExit($sliceMs)) {
                        $exited = $true
                        break
                    }
                }

                if (-not $exited) {
                    if ($inputMode -ceq "stdin" -and (-not $stdinClosed)) {
                        try { $proc.StandardInput.Close() } catch {}
                    }
                    Stop-ProcessTree $proc
                    try {
                        if ($errTask.Wait(200) -and $errTask.Result.Length -gt 0) {
                            [Console]::Error.Write($errTask.Result)
                        }
                    } catch {}
                    Fail-Closed ((Decode-U 'loop guard \u6267\u884c\u8d85\u8fc7 ') + $hookTimeoutSeconds.ToString([System.Globalization.CultureInfo]::InvariantCulture) + (Decode-U 's \u8d85\u65f6\u9884\u7b97\uff0c\u5df2\u5f3a\u5236\u56de\u6536\u5b50\u8fdb\u7a0b\u5e76\u6309 fail-closed \u62e6\u622a'))
                }

                $proc.WaitForExit()
                $rc = $proc.ExitCode
                $outText = $outTask.GetAwaiter().GetResult()
                $errText = $errTask.GetAwaiter().GetResult()

                if ($script:hookProtocol -ceq "decision-json") {
                    if ($rc -eq 0 -and (Test-ValidDecisionJson $outText)) {
                        [Console]::Out.Write($outText)
                        if ($errText.Length -gt 0) { [Console]::Error.Write($errText) }
                        exit 0
                    }
                    if ($errText.Length -gt 0) { [Console]::Error.Write($errText) }
                    Fail-Closed ((Decode-U 'decision-json \u6a21\u5f0f\u4e0b loop guard \u8fd4\u56de\u975e\u6cd5\u54cd\u5e94\u6216\u5f02\u5e38\u9000\u51fa\uff08rc=') + $rc + (Decode-U '\uff09'))
                }

                if ($script:hookProtocol -ceq "exit-code") {
                    if ($rc -eq 0) {
                        exit 0
                    }
                    if ($rc -eq 2) {
                        if ($errText.Length -gt 0) { [Console]::Error.Write($errText) }
                        exit 2
                    }
                    if ($errText.Length -gt 0) { [Console]::Error.Write($errText) }
                    Fail-Closed ((Decode-U 'exit-code \u6a21\u5f0f\u4e0b loop guard \u5f02\u5e38\u9000\u51fa\uff08rc=') + $rc + (Decode-U '\uff09'))
                }

                # `auto` or `cli` mode
                if ($rc -eq 0) {
                    if ($outText.Length -gt 0) { [Console]::Out.Write($outText) }
                    if ($errText.Length -gt 0) { [Console]::Error.Write($errText) }
                    exit 0
                }

                $hasGuardSig = (
                    $outText.Contains('"allowed":') `
                    -or $errText.Contains('GUARD BLOCKED:') `
                    -or $errText.Contains('ERROR:') `
                    -or $errText.Contains('LOOP GUARD FAIL-CLOSED:')
                )
                if ($allowUvFallback -and (-not $hasGuardSig)) {
                    # Fall through to Step 5 when `uv` itself failed to launch `loop guard` in legacy CLI/env mode.
                } else {
                    if ($outText.Length -gt 0) { [Console]::Out.Write($outText) }
                    if ($errText.Length -gt 0) { [Console]::Error.Write($errText) }
                    exit 2
                }
            }
        } finally {
            try { $proc.Dispose() } catch {}
        }
    }

    # 5. Missing `loop`: fail-closed evaluation across all promised entrypoints (Blueprint section 4.2 #2).
    if (($script:hookProtocol -ceq "auto") -and ($inputMode -ceq "stdin")) {
        $isRedir = $true
        try { $isRedir = [Console]::IsInputRedirected } catch { $isRedir = $true }
        if ($isRedir -and (Read-SniffStdinForDecisionJson)) {
            $script:failProtocol = "decision-json"
        }
    }
    # Entry 0: formal hook protocols (`exit-code` / `decision-json`) always fail closed when `loop` is missing
    if (($script:hookProtocol -ceq "exit-code") -or ($script:hookProtocol -ceq "decision-json")) {
        Fail-Closed ((Decode-U '\u627e\u4e0d\u5230\u53ef\u6267\u884c loop\uff0c\u6b63\u5f0f Hook \u534f\u8bae\uff08') + $script:hookProtocol + (Decode-U '\uff09\u4e0b\u62d2\u7edd\u653e\u884c'))
    }

    $canonLoopHome = Resolve-ExpectedLoopHome
    if ($null -eq $canonLoopHome) {
        Fail-Closed (Decode-U '\u627e\u4e0d\u5230\u53ef\u6267\u884c loop\uff0c\u4e14\u65e0\u6cd5\u89e3\u6790\u5408\u6cd5\u7684 Loop \u6839\u76ee\u5f55\uff08XXN_LOOP_HOME / USERPROFILE\uff09')
    }

    # Entry 1: strict mode or --require-session-root
    $strictEntry = Get-EnvEntry "XXN_LOOP_HOOK_STRICT"
    $strictEnv = if ($strictEntry[0]) { [string]$strictEntry[1] } else { "" }
    if (($strictEnv -ceq "1") -or $requireSessionRoot) {
        Fail-Closed (Decode-U '\u627e\u4e0d\u5230\u53ef\u6267\u884c loop\uff0c\u5df2\u542f\u7528\u4e25\u683c\u6a21\u5f0f\uff08XXN_LOOP_HOOK_STRICT=1 \u6216 --require-session-root\uff09\uff0c\u62d2\u7edd\u653e\u884c')
    }

    # Entry 2: explicit --session-root (carrying a Loop session root entrypoint always fails closed without `loop`)
    if ($hasSessionRoot) {
        Fail-Closed (Decode-U '\u627e\u4e0d\u5230\u53ef\u6267\u884c loop\uff0c\u4e14\u663e\u5f0f\u4f20\u5165\u4e86 --session-root\uff08\u643a\u5e26 Loop \u4f1a\u8bdd\u6839\u5165\u53e3\uff09\uff0c\u62d2\u7edd\u653e\u884c')
    }

    # Entry 3: environment XXN_LOOP_SESSION_ROOT (including empty or outside Loop home, always fails closed without `loop`)
    $envSrEntry = Get-EnvEntry "XXN_LOOP_SESSION_ROOT"
    if ($envSrEntry[0]) {
        Fail-Closed (Decode-U '\u627e\u4e0d\u5230\u53ef\u6267\u884c loop\uff0c\u4e14\u5df2\u8bbe\u7f6e\u73af\u5883\u53d8\u91cf XXN_LOOP_SESSION_ROOT\uff08\u643a\u5e26 Loop \u4f1a\u8bdd\u6839\u5165\u53e3\uff09\uff0c\u62d2\u7edd\u653e\u884c')
    }

    # Entry 4: stdin payload mode (cannot inspect JSON session_root/cwd without `loop`)
    if ($inputMode -ceq "stdin") {
        $isRedirected = $true
        try { $isRedirected = [Console]::IsInputRedirected } catch { $isRedirected = $true }
        if ($isRedirected) {
            Fail-Closed (Decode-U '\u627e\u4e0d\u5230\u53ef\u6267\u884c loop\uff0c\u65e0\u6cd5\u89e3\u6790 stdin JSON \u4e2d\u7684 session_root \u4e0e cwd\uff0c\u62d2\u7edd\u653e\u884c')
        }
        Fail-Closed (Decode-U '\u627e\u4e0d\u5230\u53ef\u6267\u884c loop\uff0c\u4e14\u672a\u63d0\u4f9b\u547d\u4ee4\u884c\u53c2\u6570\u6216 XXN_LOOP_GUARD_COMMAND\uff0c\u62d2\u7edd\u653e\u884c')
    }

    # Entry 5: physical current working directory
    $locInfo = Get-Location
    if ($null -eq $locInfo -or $locInfo.Provider.Name -cne "FileSystem") {
        Fail-Closed (Decode-U '\u627e\u4e0d\u5230\u53ef\u6267\u884c loop\uff0c\u4e14\u65e0\u6cd5\u83b7\u53d6\u6216\u89c4\u8303\u5316\u5f53\u524d\u7269\u7406\u5de5\u4f5c\u76ee\u5f55\uff0c\u62d2\u7edd\u653e\u884c')
    }
    $canonPwd = Resolve-PhysicalPath ([string]$locInfo.ProviderPath)
    if ($null -eq $canonPwd) {
        Fail-Closed (Decode-U '\u627e\u4e0d\u5230\u53ef\u6267\u884c loop\uff0c\u4e14\u65e0\u6cd5\u83b7\u53d6\u6216\u89c4\u8303\u5316\u5f53\u524d\u7269\u7406\u5de5\u4f5c\u76ee\u5f55\uff0c\u62d2\u7edd\u653e\u884c')
    }
    if (Test-SameOrWithin $canonPwd $canonLoopHome) {
        Fail-Closed (Decode-U '\u627e\u4e0d\u5230\u53ef\u6267\u884c loop\uff0c\u4e14\u5f53\u524d\u5de5\u4f5c\u76ee\u5f55\u4f4d\u4e8e Loop \u6839\u76ee\u5f55\u5185\uff0c\u62d2\u7edd\u653e\u884c')
    }

    # Entry 6: confirmed non-Loop invocation in CLI/env command mode strictly outside Loop home
    if ($script:hookProtocol -ceq "decision-json") {
        Write-Utf8Stdout '{"decision":"allow"}'
    }
    exit 0
} catch {
    Fail-Closed ((Decode-U '\u5b88\u95e8 Hook \u5185\u90e8\u5f02\u5e38: ') + $_.Exception.Message)
}
