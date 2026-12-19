# Rhino MCP installer for Claude Desktop (Windows).
# Run it by double-clicking install.bat, or with the one-line command in the README.
# It copies the server to your user folder and adds it to Claude Desktop's config (with a backup).
# No pip packages are needed: the server only uses the Python standard library.
$ErrorActionPreference = 'Stop'
$Name    = 'rhino'
$Server  = 'rhino_mcp_server.py'
$Repo    = 'Abdelrahman-Eissawy/rhino-mcp'
$Branch  = 'main'
$Target  = Join-Path $env:USERPROFILE 'mcp-servers\rhino-mcp'

function Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }

# 1. Server files: from this folder if the script sits next to them, otherwise downloaded from GitHub
Step "Copying the server to $Target"
New-Item -ItemType Directory -Force -Path $Target | Out-Null
$here = if ($PSScriptRoot) { $PSScriptRoot } else { '' }
$src = $null
if ($here -and (Test-Path (Join-Path $here 'mcp'))) { $src = $here }
else {
    $zip = Join-Path $env:TEMP 'rhino-mcp.zip'
    $tmp = Join-Path $env:TEMP 'rhino-mcp-unzip'
    Invoke-WebRequest "https://github.com/$Repo/archive/refs/heads/$Branch.zip" -OutFile $zip -UseBasicParsing
    if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
    Expand-Archive $zip -DestinationPath $tmp
    $src = (Get-ChildItem $tmp -Directory | Select-Object -First 1).FullName
}
if ((Resolve-Path $src).Path.TrimEnd('\') -ne (Resolve-Path $Target).Path.TrimEnd('\')) {
    Copy-Item (Join-Path $src 'mcp'), (Join-Path $src 'rhino_bridge') -Destination $Target -Recurse -Force
}
$Bridge = Join-Path $Target 'rhino_bridge\aec_rhino_bridge.py'

# 2. A real python.exe for Claude to start the server with. Rhino 8 ships its own, which is a fine fallback.
Step 'Finding Python'
$cands = @()
foreach ($n in 'python', 'python3') { $c = Get-Command $n -ErrorAction SilentlyContinue; if ($c) { $cands += $c.Source } }
$cands += Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\python.exe') -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object FullName
$cands += Get-ChildItem (Join-Path $env:USERPROFILE '.rhinocode\py3*\python.exe') -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object FullName
$py = $cands | Where-Object { $_ -and (Test-Path $_) -and ($_ -notmatch 'WindowsApps') } | Select-Object -First 1
if (-not $py) { throw 'No python.exe found. Open Rhino 8 once and run any Python script in its Script Editor (that installs Rhino''s Python), or install Python 3 from python.org. Then run this installer again.' }
Write-Host "Python: $py"

# 3. Claude Desktop config. The Microsoft Store / MSIX build keeps its own copy, so both places are updated.
Step 'Adding the server to Claude Desktop'
$configs = @((Join-Path $env:APPDATA 'Claude\claude_desktop_config.json'))
Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Packages') -Directory -Filter 'Claude_*' -ErrorAction SilentlyContinue | ForEach-Object {
    $configs += (Join-Path $_.FullName 'LocalCache\Roaming\Claude\claude_desktop_config.json')
}
$entry = [pscustomobject]@{ command = $py; args = @((Join-Path $Target "mcp\$Server")) }
$done = 0
foreach ($path in $configs) {
    $dir = Split-Path $path
    if (-not (Test-Path $dir)) { continue }   # that build of Claude Desktop isn't installed
    $cfg = [pscustomobject]@{}
    if (Test-Path $path) {
        $raw = [IO.File]::ReadAllText($path)
        if ($raw.Trim()) {
            try { $cfg = $raw | ConvertFrom-Json } catch { throw "Could not read $path (it is not valid JSON). Fix or delete it, then run the installer again." }
            Copy-Item $path "$path.backup-$(Get-Date -Format yyyyMMdd-HHmmss)"
        }
    }
    if (-not $cfg.PSObject.Properties['mcpServers']) { $cfg | Add-Member -NotePropertyName mcpServers -NotePropertyValue ([pscustomobject]@{}) }
    if ($cfg.mcpServers.PSObject.Properties[$Name]) { $cfg.mcpServers.PSObject.Properties.Remove($Name) }
    $cfg.mcpServers | Add-Member -NotePropertyName $Name -NotePropertyValue $entry
    [IO.File]::WriteAllText($path, ($cfg | ConvertTo-Json -Depth 32), (New-Object Text.UTF8Encoding($false)))
    Write-Host "Updated $path"
    $done++
}
if ($done -eq 0) {
    Write-Host 'Claude Desktop was not found on this PC. Install it from https://claude.ai/download, open it once, then run this installer again.' -ForegroundColor Yellow
    exit 1
}

Step 'Done. Two steps left'
Write-Host '1) In Rhino, paste this line in the command line and press Enter. It starts the bridge:'
Write-Host ''
Write-Host "   _-ScriptEditor _Run `"$Bridge`"" -ForegroundColor Green
Write-Host ''
Write-Host '   To start it with Rhino every time: Tools > Options > General >'
Write-Host '   "Run these commands every time Rhino starts", and paste the same line there.'
Write-Host '2) Quit Claude Desktop fully (right-click its icon near the clock, Quit) and open it again.'
