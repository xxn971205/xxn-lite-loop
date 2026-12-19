Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Target = ""
$Wheel = ""
$WithHelperSkills = $false
$SkipToolInstall = $false
$DryRun = $false
$Help = $false

for ($Index = 0; $Index -lt $args.Count; $Index++) {
    $Flag = $args[$Index]
    switch ($Flag) {
        { $_ -in "-Target", "-Wheel" } {
            $Index++
            $Value = if ($Index -lt $args.Count) { [string]$args[$Index] } else { "" }
            if ([string]::IsNullOrWhiteSpace($Value) -or $Value.StartsWith("-")) {
                [Console]::Error.WriteLine("ERROR: $Flag 缺少参数值")
                exit 2
            }
            if ($Flag -eq "-Target") { $Target = $Value } else { $Wheel = $Value }
        }
        "-WithHelperSkills" { $WithHelperSkills = $true }
        "-SkipToolInstall"  { $SkipToolInstall = $true }
        "-DryRun"           { $DryRun = $true }
        "-Help"             { $Help = $true }
        default {
            [Console]::Error.WriteLine("ERROR: 未知参数: $Flag")
            exit 2
        }
    }
}

if ($Help) {
    @"
用法: pwsh -File install.ps1 [选项]

选项:
  -Target <目录>         指定技能安装根目录（默认 ~/.agents/skills，若 ~/.claude 存在则同步 ~/.claude/skills）
  -Wheel <路径>          指定本地 .whl 文件供 uv tool install 安装（默认安装当前仓库目录）
  -WithHelperSkills      额外注册随包辅助技能（绝不覆盖目标目录中已存在的同名技能）
  -SkipToolInstall       跳过 uv tool install，仅注册技能与执行升级检查
  -DryRun                仅预览计划动作，不写入或删除任何文件
  -Help                  显示本帮助
"@
    exit 0
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ResolvedScriptDir = (Resolve-Path -LiteralPath $ScriptDir).Path
$SkillName = "xxn-lite-loop"
$HelpSkillName = "xxn-lite-loop-help"
$RetroSkillName = "xxn-lite-loop-retro"
$LegacyLoopHelpSha256 = "187e417108e7c7f2bb02c683216b448947dae8c615d35d413db5a91965299989"
$BundledSkillsDir = Join-Path $ResolvedScriptDir "src\xxn_lite_loop\skills"

$HomeDir = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }

if (-not $SkipToolInstall) {
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uvCmd) {
        Write-Error "未找到 uv。请先安装 uv（无需系统 python3）：powershell -ExecutionPolicy ByPass -c `"irm https://astral.sh/uv/install.ps1 | iex`""
        exit 1
    }
    $InstallSrc = if ($Wheel) { $Wheel } else { $ResolvedScriptDir }
    if ($DryRun) {
        Write-Output "[dry-run] 将执行: uv tool install --force --reinstall `"$InstallSrc`""
    } else {
        & uv tool install --force --reinstall $InstallSrc
        if ($LASTEXITCODE -ne 0) {
            exit $LASTEXITCODE
        }
    }
}

$SkillRoots = @()
if ($Target) {
    $SkillRoots += $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Target)
} else {
    $SkillRoots += (Join-Path $HomeDir ".agents\skills")
    $ClaudeDir = Join-Path $HomeDir ".claude"
    if (Test-Path -LiteralPath $ClaudeDir -PathType Container) {
        $SkillRoots += (Join-Path $ClaudeDir "skills")
    }
}

function Test-IsReparsePoint([System.IO.FileSystemInfo]$Item) {
    return [bool]($Item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)
}

function Expand-LoopHome([string]$RawHome) {
    if ([string]::IsNullOrWhiteSpace($RawHome)) {
        return (Join-Path $HomeDir ".xxn-loop")
    }
    if ($RawHome -eq "~") {
        return $HomeDir
    }
    if ($RawHome.StartsWith("~/") -or $RawHome.StartsWith("~\")) {
        return (Join-Path $HomeDir $RawHome.Substring(2))
    }
    return $RawHome
}

function Normalize-PathKey([string]$PathValue) {
    $Trimmed = $PathValue.TrimEnd('\', '/')
    if ([string]::IsNullOrEmpty($Trimmed)) {
        return "/"
    }
    if ($Trimmed -match '^[A-Za-z]:$') {
        return "$Trimmed\"
    }
    return $Trimmed
}

function Get-CanonicalPath([string]$PathValue, [int]$LinkDepth = 0) {
    if ($LinkDepth -ge 16 -or [string]::IsNullOrWhiteSpace($PathValue)) {
        return $null
    }
    $Item = Get-Item -LiteralPath $PathValue -Force -ErrorAction SilentlyContinue
    if ($null -eq $Item) {
        return $null
    }
    $Full = $Item.FullName
    $Parent = Split-Path -Parent $Full
    $Leaf = Split-Path -Leaf $Full
    if (-not [string]::IsNullOrEmpty($Parent) -and -not [string]::IsNullOrEmpty($Leaf) -and $Parent -ne $Full) {
        $CanonParent = Get-CanonicalPath $Parent $LinkDepth
        if ($null -ne $CanonParent) {
            $Full = Join-Path $CanonParent $Leaf
        }
    }
    $CurItem = Get-Item -LiteralPath $Full -Force -ErrorAction SilentlyContinue
    if ($null -ne $CurItem -and (Test-IsReparsePoint $CurItem)) {
        $LinkDest = $null
        if ($CurItem.PSObject.Properties.Match("ResolvedTarget").Count -gt 0 -and -not [string]::IsNullOrEmpty($CurItem.ResolvedTarget)) {
            $LinkDest = $CurItem.ResolvedTarget
        } elseif ($CurItem.PSObject.Properties.Match("Target").Count -gt 0 -and $CurItem.Target) {
            $FirstTarget = @($CurItem.Target)[0]
            if (-not [string]::IsNullOrEmpty($FirstTarget)) {
                if ($FirstTarget.StartsWith("\??\")) {
                    $FirstTarget = $FirstTarget.Substring(4)
                }
                $LinkDest = if ([System.IO.Path]::IsPathRooted($FirstTarget)) {
                    $FirstTarget
                } else {
                    [System.IO.Path]::GetFullPath((Join-Path (Split-Path -Parent $Full) $FirstTarget))
                }
            }
        }
        if (-not [string]::IsNullOrEmpty($LinkDest)) {
            $Resolved = Get-CanonicalPath $LinkDest ($LinkDepth + 1)
            if ($null -ne $Resolved) {
                return $Resolved
            }
        }
    }
    return (Normalize-PathKey $Full)
}

function Test-SamePath([string]$PathA, [string]$PathB) {
    $CanonA = Get-CanonicalPath $PathA
    $CanonB = Get-CanonicalPath $PathB
    if ($null -eq $CanonA -or $null -eq $CanonB) {
        return $false
    }
    return [string]::Equals($CanonA, $CanonB, [System.StringComparison]::OrdinalIgnoreCase)
}

function Install-MainSkill([string]$RootDir) {
    $Dest = Join-Path $RootDir $SkillName
    if ((Test-SamePath $ResolvedScriptDir $Dest) -or (Test-Path -LiteralPath (Join-Path $Dest ".git"))) {
        Write-Output "[skip] 目标目录与源码仓库相同或为 Git 检出，跳过写操作: $Dest"
        return
    }

    if ($DryRun) {
        Write-Output "[dry-run] 将注册主技能 $SkillName -> $Dest"
        foreach ($Legacy in @("references", "scripts", "hooks")) {
            $LegacyPath = Join-Path $Dest $Legacy
            if (Test-Path -LiteralPath $LegacyPath) {
                Write-Output "[dry-run] 将清理目标安装目录旧 v2 副本: $LegacyPath"
            }
        }
        return
    }

    New-Item -ItemType Directory -Path $Dest -Force | Out-Null
    foreach ($Legacy in @("references", "scripts", "hooks")) {
        $LegacyPath = Join-Path $Dest $Legacy
        if (Test-Path -LiteralPath $LegacyPath) {
            Remove-Item -LiteralPath $LegacyPath -Recurse -Force
            Write-Output "已清理目标安装目录旧 v2 副本: $LegacyPath"
        }
    }

    Copy-Item -LiteralPath (Join-Path $ResolvedScriptDir "SKILL.md") -Destination (Join-Path $Dest "SKILL.md") -Force
    $ReadmePath = Join-Path $ResolvedScriptDir "README.md"
    if (Test-Path -LiteralPath $ReadmePath -PathType Leaf) {
        Copy-Item -LiteralPath $ReadmePath -Destination (Join-Path $Dest "README.md") -Force
    }
    Write-Output "已注册 $SkillName -> $Dest"
}

function Get-LfNormalizedSha256([string]$FilePath) {
    $RawBytes = [System.IO.File]::ReadAllBytes($FilePath)
    $Clean = [System.Collections.Generic.List[byte]]::new($RawBytes.Length)
    foreach ($B in $RawBytes) {
        if ($B -ne 13) {
            $Clean.Add($B)
        }
    }
    $Sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $HashBytes = $Sha.ComputeHash($Clean.ToArray())
        return ([System.BitConverter]::ToString($HashBytes) -replace "-", "").ToLowerInvariant()
    } finally {
        $Sha.Dispose()
    }
}

$Script:LastHelpSkillRegistered = $false

function Install-NativeSkill([string]$RootDir, [string]$Name) {
    $Script:LastHelpSkillRegistered = $false
    $Src = Join-Path $BundledSkillsDir $Name
    $SrcSkill = Join-Path $Src "SKILL.md"
    if (-not (Test-Path -LiteralPath $SrcSkill -PathType Leaf)) {
        return
    }
    $Dest = Join-Path $RootDir $Name
    $DestItem = Get-Item -LiteralPath $Dest -Force -ErrorAction SilentlyContinue
    if ($null -ne $DestItem) {
        if (Test-IsReparsePoint $DestItem) {
            [Console]::Error.WriteLine("WARNING: 目标原生技能目录是符号链接，未覆盖: $Dest")
            return
        }
        if (-not $DestItem.PSIsContainer) {
            [Console]::Error.WriteLine("WARNING: 目标原生技能路径不是目录，未覆盖: $Dest")
            return
        }
    }
    $DestGit = Get-Item -LiteralPath (Join-Path $Dest ".git") -Force -ErrorAction SilentlyContinue
    if ((Test-SamePath $Src $Dest) -or ($null -ne $DestGit)) {
        Write-Output "[skip] 目标目录与源码目录相同或为 Git 检出，跳过写操作: $Dest"
        return
    }
    $DestSkill = Join-Path $Dest "SKILL.md"
    $DestSkillItem = Get-Item -LiteralPath $DestSkill -Force -ErrorAction SilentlyContinue
    if ($null -ne $DestSkillItem) {
        if ((Test-IsReparsePoint $DestSkillItem) -or $DestSkillItem.PSIsContainer) {
            [Console]::Error.WriteLine("WARNING: 目标原生技能文件是符号链接或非常规文件，未覆盖: $DestSkill")
            return
        }
    }
    if ($DryRun) {
        $Script:LastHelpSkillRegistered = $true
        Write-Output "[dry-run] 将注册默认原生技能 $Name -> $Dest"
        return
    }
    $TmpSkill = $null
    try {
        New-Item -ItemType Directory -Path $Dest -Force | Out-Null
        $TmpSkill = Join-Path $Dest ".SKILL.md.tmp.$([guid]::NewGuid().ToString('N'))"
        Copy-Item -LiteralPath $SrcSkill -Destination $TmpSkill -Force
        if ($null -ne [System.IO.File].GetMethod("Move", [type[]]@([string], [string], [bool]))) {
            [System.IO.File]::Move($TmpSkill, $DestSkill, $true)
        } elseif ($null -ne $DestSkillItem) {
            [System.IO.File]::Replace($TmpSkill, $DestSkill, [NullString]::Value)
        } else {
            [System.IO.File]::Move($TmpSkill, $DestSkill)
        }
    } catch {
        if ($TmpSkill -and (Test-Path -LiteralPath $TmpSkill)) {
            Remove-Item -LiteralPath $TmpSkill -Force -ErrorAction SilentlyContinue
        }
        [Console]::Error.WriteLine("WARNING: 写入默认原生技能失败，已跳过该根目录: $Dest")
        return
    }
    $Script:LastHelpSkillRegistered = $true
    Write-Output "已注册 $Name -> $Dest"
}

function Remove-LegacyLoopHelpSkill([string]$RootDir) {
    $Legacy = Join-Path $RootDir "loop-help"
    $Item = Get-Item -LiteralPath $Legacy -Force -ErrorAction SilentlyContinue
    if ($null -eq $Item) {
        return
    }
    $LegacyFull = $Item.FullName
    if (Test-IsReparsePoint $Item) {
        [Console]::Error.WriteLine("WARNING: 旧名技能目录是符号链接，未处理: $LegacyFull")
        return
    }
    $LoopHome = Expand-LoopHome $env:XXN_LOOP_HOME
    $PersonalSkillsRoot = Join-Path $LoopHome "skills"
    $PersonalLegacy = Join-Path $PersonalSkillsRoot "loop-help"
    if ((Test-SamePath $RootDir $PersonalSkillsRoot) -or (Test-SamePath $LegacyFull $PersonalLegacy)) {
        [Console]::Error.WriteLine("WARNING: 检测到个人覆盖目录，不由安装器删除；请手动改名为 ${HelpSkillName}: $LegacyFull")
        return
    }
    if (-not $Item.PSIsContainer) {
        [Console]::Error.WriteLine("WARNING: 检测到旧名技能目录含非托管内容，已保留；确认无用后可手动删除: $LegacyFull")
        return
    }
    $GitMarker = Get-Item -LiteralPath (Join-Path $LegacyFull ".git") -Force -ErrorAction SilentlyContinue
    if ($null -ne $GitMarker) {
        [Console]::Error.WriteLine("WARNING: 旧名目录是 Git 检出，未处理: $LegacyFull")
        return
    }
    try {
        $Children = @(Get-ChildItem -LiteralPath $LegacyFull -Force)
    } catch {
        [Console]::Error.WriteLine("WARNING: 无法读取旧名技能目录，已保留；确认无用后可手动删除: $LegacyFull")
        return
    }
    $Matched = $false
    if (
        $Children.Count -eq 1 -and
        $null -ne $Children[0] -and
        [string]::Equals($Children[0].Name, "SKILL.md", [System.StringComparison]::Ordinal) -and
        (-not $Children[0].PSIsContainer) -and
        (-not (Test-IsReparsePoint $Children[0]))
    ) {
        $ActualSha = ""
        try {
            $ActualSha = Get-LfNormalizedSha256 $Children[0].FullName
        } catch {
            $ActualSha = ""
        }
        if ($ActualSha -eq $LegacyLoopHelpSha256) {
            $Matched = $true
        }
    }
    if ($Matched) {
        if ($DryRun) {
            Write-Output "[dry-run] 将清理旧名托管技能目录: $LegacyFull"
        } else {
            try {
                Remove-Item -LiteralPath $LegacyFull -Recurse -Force -ErrorAction Stop
                Write-Output "已清理旧名托管技能目录: $LegacyFull"
            } catch {
                [Console]::Error.WriteLine("WARNING: 无法清理旧名托管技能目录，已跳过并继续；请检查权限后手动删除: $LegacyFull")
            }
        }
        return
    }
    [Console]::Error.WriteLine("WARNING: 检测到旧名技能目录含非托管内容，已保留；确认无用后可手动删除: $LegacyFull")
}

function Install-HelperSkills([string]$RootDir) {
    if (-not (Test-Path -LiteralPath $BundledSkillsDir -PathType Container)) {
        return
    }
    foreach ($Child in Get-ChildItem -LiteralPath $BundledSkillsDir -Directory) {
        if ($Child.Name -in @($HelpSkillName, $RetroSkillName)) {
            continue
        }
        if (-not (Test-Path -LiteralPath (Join-Path $Child.FullName "SKILL.md") -PathType Leaf)) {
            continue
        }
        $Dest = Join-Path $RootDir $Child.Name
        if (Test-Path -LiteralPath $Dest) {
            Write-Output "辅助技能已存在，跳过不覆盖: $Dest"
            continue
        }
        if ($DryRun) {
            Write-Output "[dry-run] 将注册辅助技能 $($Child.Name) -> $Dest"
        } else {
            New-Item -ItemType Directory -Path $RootDir -Force | Out-Null
            Copy-Item -LiteralPath $Child.FullName -Destination $Dest -Recurse -Force
            Write-Output "已注册辅助技能 $($Child.Name) -> $Dest"
        }
    }
}

function Test-LegacyGuardHookConflicts {
    $LoopHome = Expand-LoopHome $env:XXN_LOOP_HOME
    $CwdDir = (Get-Location).Path
    $Candidates = [System.Collections.Generic.List[string]]::new()
    foreach ($P in @(
        (Join-Path $HomeDir ".claude\settings.json"),
        (Join-Path $HomeDir ".claude\settings.local.json"),
        (Join-Path $HomeDir ".codex\hooks.json"),
        (Join-Path $HomeDir ".gemini\config\hooks.json"),
        (Join-Path $HomeDir ".agents\hooks.json"),
        (Join-Path $LoopHome "hooks.json"),
        (Join-Path $CwdDir ".claude\settings.json"),
        (Join-Path $CwdDir ".codex\hooks.json"),
        (Join-Path $CwdDir ".agents\hooks.json")
    )) {
        $Candidates.Add($P)
    }
    $AgyBase = Join-Path $HomeDir ".t3\userdata\providers\antigravity"
    if (Test-Path -LiteralPath $AgyBase -PathType Container) {
        foreach ($Inst in Get-ChildItem -LiteralPath $AgyBase -Force -ErrorAction SilentlyContinue) {
            $Hooks = Join-Path $Inst.FullName "config\hooks.json"
            if (Test-Path -LiteralPath $Hooks -PathType Leaf) {
                $Candidates.Add($Hooks)
            }
        }
    }
    $Seen = @{}
    $Found = $false
    foreach ($Cfg in $Candidates) {
        if (-not (Test-Path -LiteralPath $Cfg -PathType Leaf)) {
            continue
        }
        $Key = (Resolve-Path -LiteralPath $Cfg).Path.ToLowerInvariant()
        if ($Seen.ContainsKey($Key)) {
            continue
        }
        $Seen[$Key] = $true
        $Text = Get-Content -LiteralPath $Cfg -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
        if ($Text -and $Text.Contains("guard-command.mjs")) {
            [Console]::Error.WriteLine("WARNING: 检测到旧版 v2 守门 Hook 引用 (guard-command.mjs): $Cfg")
            $Found = $true
        }
    }
    if ($Found) {
        [Console]::Error.WriteLine("WARNING: 请将上述旧版 guard-command.mjs 配置替换为 v3 守门脚本（运行 ``loop guard --print-hook-paths`` 获取 loop-guard.ps1 路径）。")
    }
}

function Sync-GuardHooks {
    $HooksDir = Join-Path (Expand-LoopHome $env:XXN_LOOP_HOME) "hooks"
    if ($DryRun) {
        Write-Output "[dry-run] 将同步守门脚本到 $HooksDir"
        return
    }
    [System.IO.Directory]::CreateDirectory($HooksDir) | Out-Null
    foreach ($Name in @("loop-guard.sh", "loop-guard.ps1")) {
        $Source = Join-Path $ResolvedScriptDir "src/xxn_lite_loop/hooks/$Name"
        $Dest = Join-Path $HooksDir $Name
        $Tmp = Join-Path $HooksDir ".$Name.$([guid]::NewGuid().ToString('N'))"
        try {
            [System.IO.File]::Copy($Source, $Tmp)
            if ([System.IO.File]::Exists($Dest)) {
                [System.IO.File]::Replace($Tmp, $Dest, [NullString]::Value)
            } else {
                [System.IO.File]::Move($Tmp, $Dest)
            }
        } finally {
            [System.IO.File]::Delete($Tmp)
        }
    }
}

Sync-GuardHooks
foreach ($RootDir in $SkillRoots) {
    Install-MainSkill $RootDir
    Install-NativeSkill $RootDir $RetroSkillName
    Install-NativeSkill $RootDir $HelpSkillName
    if ($Script:LastHelpSkillRegistered) {
        Remove-LegacyLoopHelpSkill $RootDir
    }
    if ($WithHelperSkills) {
        Install-HelperSkills $RootDir
    }
}

Test-LegacyGuardHookConflicts

if ($DryRun) {
    Write-Output "预览完成（-DryRun 未做任何磁盘改动）。"
} else {
    Write-Output "安装完成。"
    Write-Output "下一步：在任意仓库目录运行 loop help 查看当前状态与推荐动作"
    Write-Output "体检：loop doctor --format text"
}
