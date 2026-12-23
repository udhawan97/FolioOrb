# Exercise only a staged installer on a fresh, disposable GitHub-hosted VM.
# The workflow checks the immutable artifact, manifest and both hashes first.
$ErrorActionPreference = 'Stop'
if ($env:FOLIOORB_RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:RUNNER_OS -ne 'Windows' -or
    $env:RUNNER_ARCH -ne 'X64' -or !$env:RUNNER_TEMP -or $env:GITHUB_ACTIONS -ne 'true') {
    throw 'This acceptance check is limited to GitHub-hosted Windows x64.'
}

$client = 'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
$runtime = @("HKLM:\SOFTWARE\WOW6432Node\$client", "HKCU:\SOFTWARE\$client") |
    ForEach-Object { Get-ItemPropertyValue -LiteralPath $_ -Name pv -ErrorAction SilentlyContinue } |
    Where-Object { $_ -and [version]$_ -gt [version]'0.0.0.0' } | Select-Object -First 1
if (!$runtime) { throw 'Missing WebView2. Do not allow an automatic bootstrapper download.' }
if ((Get-Process FolioOrb -ErrorAction SilentlyContinue) -or
    (Test-Path "$env:LOCALAPPDATA\Programs\FolioOrb") -or
    (Test-Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{7C4B2E9A-3D5F-4A21-9E6C-1F0A8B7D2C34}_is1')) {
    throw 'Expected a clean VM without FolioOrb.'
}

$root = New-Item -Type Directory -Path (Join-Path $env:RUNNER_TEMP ([guid]::NewGuid().ToString()))
$destination = Join-Path $root.FullName 'app'
$exe = Join-Path $destination 'FolioOrb.exe'
$env:FOLIOORB_DATA_DIR = Join-Path $root.FullName 'profile'
$database = Join-Path $env:FOLIOORB_DATA_DIR 'database\portfolio.db'
$env:DATABASE_URL = "sqlite:///$($database.Replace('\','/'))"
$env:ANTHROPIC_API_KEY = ''
$env:FOLIO_DISABLE_UPDATE_SCHEDULER = '1'
# Suppress network warm-up, but launch the real window, without the --smoke exit.
$env:FOLIOORB_SMOKE_TEST = '1'
$env:HTTP_PROXY = $env:HTTPS_PROXY = 'http://127.0.0.1:1'
$env:NO_PROXY = '127.0.0.1,localhost'
$installer = Get-Item -LiteralPath "candidate\FolioOrb-Windows-x64-${env:ASSET_TOKEN}-Setup.exe"
$before = (Get-FileHash -LiteralPath $installer.FullName).Hash
Write-Host "Windows x64 / WebView2 $runtime / installer SHA256 $before"

function Install-Candidate {
    $options = "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- /NOICONS /DIR=`"$destination`""
    # Silent Inno Setup starts the installed app. Waiting on the entire process
    # tree would wait for the app to close before testing its local interface.
    $setup = Start-Process -FilePath $installer.FullName -ArgumentList $options -PassThru
    if (!$setup.WaitForExit(120000) -or $setup.ExitCode -ne 0) { throw 'Installer failed.' }
    if (!(Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'Unexpected install destination.' }
}

function Wait-Candidate {
    $deadline = [datetime]::UtcNow.AddSeconds(90)
    do {
        Start-Sleep -Milliseconds 500
        $app = Get-Process FolioOrb -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe }
        if (!$app -or $app.MainWindowHandle -eq [IntPtr]::Zero) { continue }
        $listener = Get-NetTCPConnection -OwningProcess $app.Id -State Listen -LocalAddress 127.0.0.1 -ErrorAction SilentlyContinue
        $renderer = Get-CimInstance Win32_Process -Filter "Name='msedgewebview2.exe' AND ParentProcessId=$($app.Id)"
        if (!$listener -or !$renderer) { continue }
        $origin = "http://127.0.0.1:$($listener.LocalPort)"
        $version = Invoke-RestMethod "$origin/api/system/version" -Headers @{Origin=$origin} -NoProxy -TimeoutSec 10
        if (!$version.is_frozen -or $version.version -ne $env:APP_VERSION -or !(Test-Path -LiteralPath $database)) {
            throw 'Unexpected running app version or profile.'
        }
        # Cache the live process handle so ExitCode remains available after a fast exit.
        $null = $app.Handle
        return @{Process=$app; Origin=$origin}
    } while ([datetime]::UtcNow -lt $deadline)
    throw 'Expected the installed FolioOrb window, WebView2 process and local API.'
}

function Invoke-FixtureApi($session, $path, $method='GET', $body=$null) {
    $request = @{
        Uri="$($session.Origin)/api/$path"; Method=$method; NoProxy=$true
        Headers=@{Origin=$session.Origin}; TimeoutSec=20; MaximumRedirection=0
    }
    if ($body) { $request.ContentType='application/json'; $request.Body=($body | ConvertTo-Json) }
    Invoke-RestMethod @request
}

function Assert-CleanExit($session) {
    $code = $session.Process.ExitCode
    if ($null -eq $code -or $code -ne 0) { throw "Expected a clean FolioOrb exit, got '$code'." }
}

function Close-Candidate($session) {
    if (!$session.Process.CloseMainWindow() -or !$session.Process.WaitForExit(30000)) {
        throw 'Installed window did not close cleanly.'
    }
    Assert-CleanExit $session
}

Install-Candidate
$session = Wait-Candidate
$null = Invoke-FixtureApi $session 'portfolio/'
$book = Invoke-FixtureApi $session 'portfolio/create' POST @{name='Before restore'}
$backup = Invoke-FixtureApi $session 'review/backups' POST
if (!$book.id -or !$backup.verified) { throw 'Could not create a verified fixture backup.' }
$null = Invoke-FixtureApi $session "portfolio/$($book.id)" PATCH @{name='Later update'}
Close-Candidate $session

Install-Candidate
$session = Wait-Candidate
$books = Invoke-FixtureApi $session 'portfolio/'
if (($books | Where-Object id -eq $book.id).name -ne 'Later update') { throw 'Reinstall lost data.' }
$queued = Invoke-FixtureApi $session 'review/backups/restore' POST @{name=$backup.name}
if ($queued.status -ne 'queued' -or !$session.Process.WaitForExit(30000)) { throw 'Restore did not exit.' }
Assert-CleanExit $session
Start-Process -FilePath $exe
$session = Wait-Candidate
$books = Invoke-FixtureApi $session 'portfolio/'
$vault = Invoke-FixtureApi $session 'review/backups'
$safety = $vault.items | Where-Object name -eq $vault.last_restore.safety_backup
if ($vault.pending_restore -or $vault.last_restore.status -ne 'restored' -or !$safety.verified -or
    ($books | Where-Object id -eq $book.id).name -ne 'Before restore') {
    throw 'Restore, safety backup or restart verification failed.'
}
Close-Candidate $session
if ((Get-FileHash -LiteralPath $installer.FullName).Hash -ne $before) { throw 'Installer changed.' }
Write-Host 'Installed window, WebView2, same-version reinstall, backup and restart restore passed.'
