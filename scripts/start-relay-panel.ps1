param([string]$Config = 'config.wecom.yaml')
$ErrorActionPreference = 'Stop'
$appDir = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$python = Join-Path $appDir '.venv/Scripts/pythonw.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Create .venv and install the project with wechat,codex,wecom extras first.'
}
$configPath = [IO.Path]::GetFullPath((Join-Path $appDir $Config))
if (-not (Test-Path -LiteralPath $configPath)) {
    throw 'Create and configure config.wecom.yaml from config.example.yaml before opening the panel.'
}
Start-Process -FilePath $python -ArgumentList '-m','agent_bridge.relay.panel','--config',('"' + $configPath + '"') -WorkingDirectory $appDir -WindowStyle Normal
