[CmdletBinding()]
param(
  [string]$ProjectDir = "",
  [string]$DshCommand = "",
  [string]$PipIndex = "",
  [switch]$SkipVenv,
  [switch]$SkipHeadless,
  [switch]$NoPrompt,
  [switch]$ForceConfigure
)

$ErrorActionPreference = 'Stop'
$ExpectedDsh = '0.2.1-rc.3'

function Fail([string]$Message) {
  throw $Message
}

function Get-EnvValue {
  param(
    [System.Collections.Generic.List[string]]$Lines,
    [string]$Key
  )
  $pattern = '^\s*' + [regex]::Escape($Key) + '=(.*)$'
  foreach ($line in $Lines) {
    if ($line -match $pattern) {
      return $Matches[1].Trim()
    }
  }
  return ''
}

function Set-EnvValue {
  param(
    [System.Collections.Generic.List[string]]$Lines,
    [string]$Key,
    [string]$Value
  )
  $pattern = '^\s*' + [regex]::Escape($Key) + '='
  for ($i = 0; $i -lt $Lines.Count; $i++) {
    if ($Lines[$i] -match $pattern) {
      $Lines[$i] = "$Key=$Value"
      return
    }
  }
  $Lines.Add("$Key=$Value")
}

function Read-SecretPlain {
  param([string]$Prompt)
  $secure = Read-Host -Prompt $Prompt -AsSecureString
  if ($secure.Length -eq 0) { return '' }
  $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
  try {
    return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
  } finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
  }
}

function Update-EnvValue {
  param(
    [System.Collections.Generic.List[string]]$Lines,
    [string]$Key,
    [string]$Label,
    [switch]$Secret,
    [switch]$Force,
    [switch]$NoPrompt
  )
  if ($NoPrompt) { return }
  $current = Get-EnvValue $Lines $Key
  if (-not $Force -and -not [string]::IsNullOrWhiteSpace($current)) { return }
  $value = if ($Secret) {
    Read-SecretPlain "$Label (Enter to skip)"
  } else {
    Read-Host "$Label (Enter to skip)"
  }
  if (-not [string]::IsNullOrWhiteSpace($value)) {
    Set-EnvValue $Lines $Key $value
  }
}

try {
  if (-not $IsWindows -and $env:OS -ne 'Windows_NT') {
    Fail 'This installer supports Windows only (WeChat PC is required).'
  }
  if ([string]::IsNullOrWhiteSpace($ProjectDir)) { $ProjectDir = $PSScriptRoot }
  if ([string]::IsNullOrWhiteSpace($ProjectDir)) { Fail 'ProjectDir is empty; pass -ProjectDir explicitly.' }
  $ProjectDir = (Resolve-Path -LiteralPath $ProjectDir).Path
  $MainPy = Join-Path $ProjectDir 'main.py'
  $Requirements = Join-Path $ProjectDir 'requirements.txt'
  $PluginDir = Join-Path $ProjectDir 'dsh-integration\dsh-plugin-flowpilot'
  if (-not (Test-Path -LiteralPath $MainPy)) { Fail "main.py not found under $ProjectDir" }
  if (-not (Test-Path -LiteralPath $Requirements)) { Fail "requirements.txt not found under $ProjectDir" }
  if (-not (Test-Path -LiteralPath (Join-Path $PluginDir 'package.json'))) {
    Fail "DSH plugin source not found under $PluginDir"
  }

  try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
  } catch {}

  Write-Host '== FlowPilot installer ==' -ForegroundColor Cyan
  Write-Host "Project: $ProjectDir"

  # Python / venv
  $VenvDir = Join-Path $ProjectDir '.venv'
  $VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
  if ($SkipVenv) {
    if (-not (Test-Path -LiteralPath $VenvPython)) {
      Fail "-SkipVenv was set, but $VenvPython does not exist."
    }
    Write-Host "Using existing venv: $VenvPython"
  } elseif (-not (Test-Path -LiteralPath $VenvPython)) {
    $BasePython = $null
    $BaseArgs = @()
    $PyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($PyLauncher) {
      & $PyLauncher.Source -3.13 -c "import sys" 2>$null
      if ($LASTEXITCODE -eq 0) {
        $BasePython = $PyLauncher.Source
        $BaseArgs = @('-3.13')
      }
    }
    if (-not $BasePython) {
      $PythonCmd = Get-Command python -ErrorAction SilentlyContinue
      if (-not $PythonCmd) { Fail 'Python 3.11+ not found. Install Python 3.13 and retry.' }
      $BasePython = $PythonCmd.Source
      & $BasePython -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)"
      if ($LASTEXITCODE -ne 0) { Fail 'Python 3.11+ is required.' }
    }
    Write-Host 'Creating .venv ...'
    & $BasePython @BaseArgs -m venv $VenvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VenvPython)) {
      Fail 'Failed to create .venv.'
    }
  }

  & $VenvPython -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)"
  if ($LASTEXITCODE -ne 0) { Fail 'The venv Python is older than 3.11.' }

  Write-Host 'Installing Python dependencies ...'
  $PipArgs = @('-m', 'pip', 'install', '-r', $Requirements)
  if ($PipIndex) { $PipArgs += @('--index-url', $PipIndex) }
  & $VenvPython @PipArgs
  if ($LASTEXITCODE -ne 0) { Fail 'pip install failed.' }

  # .env
  $EnvPath = Join-Path $ProjectDir '.env'
  $EnvExample = Join-Path $ProjectDir '.env.example'
  if (-not (Test-Path -LiteralPath $EnvPath)) {
    if (-not (Test-Path -LiteralPath $EnvExample)) { Fail '.env.example is missing.' }
    Copy-Item -LiteralPath $EnvExample -Destination $EnvPath
    Write-Host 'Created .env from .env.example.'
  }
  $Lines = [System.Collections.Generic.List[string]]::new()
  $Lines.AddRange([IO.File]::ReadAllLines(
    $EnvPath, [System.Text.UTF8Encoding]::new($false)))
  if ($Lines.Count -gt 0) { $Lines[0] = $Lines[0].TrimStart([char]0xFEFF) }

  if (-not $NoPrompt) {
    Update-EnvValue $Lines 'DEEPSEEK_API_KEY' 'DeepSeek API key' -Secret -Force:$ForceConfigure
    Update-EnvValue $Lines 'QQ_APPID' 'QQ bot AppID' -Force:$ForceConfigure
    Update-EnvValue $Lines 'QQ_SECRET' 'QQ bot Secret' -Secret -Force:$ForceConfigure
    Update-EnvValue $Lines 'QQ_OWNER_OPENID' 'QQ owner openid (optional)' -Force:$ForceConfigure

    $CurrentGroups = Get-EnvValue $Lines 'WHITELIST'
    $Groups = Read-Host 'Groups/contacts to monitor (comma separated, Enter to keep current)'
    if (-not [string]::IsNullOrWhiteSpace($Groups)) {
      $Combined = if ([string]::IsNullOrWhiteSpace($CurrentGroups)) {
        $Groups.Trim()
      } else {
        $CurrentGroups + ',' + $Groups.Trim()
      }
      Set-EnvValue $Lines 'WHITELIST' $Combined
    }
  }
  if ([string]::IsNullOrWhiteSpace((Get-EnvValue $Lines 'INTERACTION_CHANNEL'))) {
    Set-EnvValue $Lines 'INTERACTION_CHANNEL' 'qq'
  }
  $Utf8NoBom = [System.Text.UTF8Encoding]::new($false)
  [IO.File]::WriteAllLines($EnvPath, $Lines.ToArray(), $Utf8NoBom)
  Write-Host "Configured: $EnvPath"

  # Node tooling / plugin package
  foreach ($name in @('node', 'npm')) {
    if (-not (Get-Command $name -ErrorAction SilentlyContinue)) {
      Fail "$name was not found. Install Node.js/npm and retry."
    }
  }
  if (-not (Get-Command pnpm -ErrorAction SilentlyContinue)) {
    $Corepack = Get-Command corepack -ErrorAction SilentlyContinue
    if ($Corepack) {
      Write-Host 'Enabling pnpm through corepack ...'
      & $Corepack.Source enable pnpm
    }
  }
  if (-not (Get-Command pnpm -ErrorAction SilentlyContinue)) {
    Fail 'pnpm is required by dsh plugin. Run "npm install -g pnpm" and retry.'
  }

  Write-Host 'Packing DSH plugin ...'
  Push-Location -LiteralPath $PluginDir
  try {
    $PackText = & npm pack --json 2>$null
    if ($LASTEXITCODE -ne 0) { Fail 'npm pack failed.' }
    $PackData = $PackText | ConvertFrom-Json
    $PackItem = @($PackData)[0]
    if (-not $PackItem -or -not $PackItem.filename) { Fail 'npm pack did not return a filename.' }
    $Tarball = Join-Path $PluginDir $PackItem.filename
  } finally {
    Pop-Location
  }
  if (-not (Test-Path -LiteralPath $Tarball)) { Fail "Tarball not found: $Tarball" }
  Write-Host "Plugin package: $Tarball"

  # DSH
  if ([string]::IsNullOrWhiteSpace($DshCommand)) {
    $DshCmd = Get-Command dsh -ErrorAction SilentlyContinue
    if (-not $DshCmd) {
      Fail 'dsh not found. Pass -DshCommand "C:\path\to\dsh.cmd" or add dsh to PATH.'
    }
    $DshCommand = $DshCmd.Source
  }
  $DshVersion = (& $DshCommand --version 2>&1 | Out-String).Trim()
  if ($DshVersion -notmatch [regex]::Escape($ExpectedDsh)) {
    Fail "DSH version mismatch. Found: $DshVersion; this plugin targets $ExpectedDsh."
  }
  Write-Host "DSH: $DshCommand ($DshVersion)"

  # Remove the pre-FlowPilot package name if an older install left it behind
  & $DshCommand plugin --profile web remove dsh-plugin-wechat-control *> $null
  & $DshCommand plugin --profile headless remove dsh-plugin-wechat-control *> $null

  Write-Host 'Installing DSH plugin (web) ...'
  & $DshCommand plugin --profile web add $Tarball
  if ($LASTEXITCODE -ne 0) { Fail 'dsh plugin add failed for profile web.' }
  if (-not $SkipHeadless) {
    Write-Host 'Installing DSH plugin (headless) ...'
    & $DshCommand plugin --profile headless add $Tarball
    if ($LASTEXITCODE -ne 0) { Fail 'dsh plugin add failed for profile headless.' }
  }

  # Local DSH plugin config
  $DshHome = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $env:USERPROFILE '.dsh' }
  New-Item -ItemType Directory -Force -Path $DshHome | Out-Null
  $ConfigPath = Join-Path $DshHome 'flowpilot.json'
  $Config = @{}
  if (Test-Path -LiteralPath $ConfigPath) {
    try {
      $Existing = Get-Content -Raw -Encoding UTF8 -LiteralPath $ConfigPath | ConvertFrom-Json
      foreach ($Prop in $Existing.PSObject.Properties) { $Config[$Prop.Name] = $Prop.Value }
    } catch {
      Write-Warning "Existing config could not be parsed; replacing: $ConfigPath"
    }
  }
  $Config['projectRoot'] = $ProjectDir.Replace('\', '/')
  $Config['python'] = $VenvPython.Replace('\', '/')
  if (-not $Config.ContainsKey('port')) { $Config['port'] = 8765 }
  if (-not $Config.ContainsKey('autoStart')) { $Config['autoStart'] = $true }
  if (-not $Config.ContainsKey('autoStop')) { $Config['autoStop'] = $true }
  $Json = $Config | ConvertTo-Json -Depth 5
  [IO.File]::WriteAllText($ConfigPath, $Json, $Utf8NoBom)
  Write-Host "DSH plugin config: $ConfigPath"

  Write-Host ''
  Write-Host 'Installation complete.' -ForegroundColor Green
  Write-Host "Next: restart DSH (dsh web) or run the project's DSH start script."
  Write-Host 'The plugin will check and start the Python service automatically.'
  Write-Host 'If startup fails, inspect data\agent.log and your WeChat login/DB access.'
  exit 0
} catch {
  Write-Host ''
  Write-Host ('Install failed: ' + $_.Exception.Message) -ForegroundColor Red
  exit 1
}
