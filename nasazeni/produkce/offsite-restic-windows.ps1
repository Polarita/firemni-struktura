<#
.SYNOPSIS
    Instalace a konfigurace nezávislého append-only Restic REST serveru pro Polarita s.r.o. na Windows (Blok 6, 3-2-1-1-0).
.DESCRIPTION
    Spouští výhradně jednatel 1001 jako Administrátor na záložním Windows uzlu.
    Server přijímá šifrované zálohy z polarita-hq výhradně v režimu --append-only --private-repos --tls:
    polarita-hq nikdy nemůže mazat ani měnit existující snímky a nemá SSH/RDP/SMB přístup k tomuto stroji.
    Retenci (restic forget --prune) řídí pouze lokální správce na tomto stroji.
.EXAMPLE
    .\offsite-restic-windows.ps1 -ListenIp 100.x.y.z -Port 8443 -DataDir "D:\Zaloha\polarita" -AllowedClientIp 100.111.119.111
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ListenIp,

    [int]$Port = 8443,

    [Parameter(Mandatory = $true)]
    [string]$DataDir,

    [string]$AllowedClientIp = "100.111.119.111",

    [string]$InstallDir = "C:\Program Files\Polarita-Offsite-Restic",

    [string]$RestServerVersion = "0.14.0",

    [ValidateSet("amd64", "arm64")]
    [string]$RestServerArch = "amd64",

    [string]$ExpectedRestServerSha256 = "",

    [string]$HtpasswdLine = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# 1. Ověření práv administrátora
$currentPrincipal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $currentPrincipal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Spusť tento skript v PowerShellu jako Administrátor."
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

# Pomocná funkce: vyhledání binárky v PATH nebo typických cestách Windows (Git for Windows / OpenSSL)
function Find-Tool([string]$Name, [string[]]$ExtraPaths) {
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in $ExtraPaths) {
        if (Test-Path $p) { return $p }
    }
    return $null
}

# 2. Stažení a ověření SHA-256 oficiální ukotvené binárky rest-server pro Windows (N30)
$ApprovedRestServerChecksums = @{
    "0.14.0:amd64" = "98e31e33816861722e0f04c7f56811a3ff2f37e006def217ad6eda8e438c9d82"
    "0.14.0:arm64" = "b870395b8b51feca23d187cca5993aaf9e4998442e6ab78cce78ee72fc619969"
}
$releaseKey = "${RestServerVersion}:${RestServerArch}"
if ($ExpectedRestServerSha256) {
    $expectedHash = $ExpectedRestServerSha256.Trim().ToLowerInvariant()
} elseif ($ApprovedRestServerChecksums.ContainsKey($releaseKey)) {
    $expectedHash = $ApprovedRestServerChecksums[$releaseKey]
} else {
    throw "Pro rest-server ${releaseKey} není evidován schválený SHA-256 otisk. Předej explicitně parametr -ExpectedRestServerSha256."
}
if ($expectedHash -notmatch '^[0-9a-f]{64}$') {
    throw "Neplatný formát očekávaného SHA-256 otisku pro rest-server: '${expectedHash}'."
}

$restExe = Join-Path $InstallDir "rest-server.exe"
$versionMarker = Join-Path $InstallDir "rest-server.sha256"
$expectedMarker = "${releaseKey}:${expectedHash}"
$currentMarker = if (Test-Path $versionMarker) { (Get-Content -Path $versionMarker -Raw).Trim() } else { "" }

if (-not (Test-Path $restExe) -or $currentMarker -ne $expectedMarker) {
    $zipName = "rest-server_${RestServerVersion}_windows_${RestServerArch}.zip"
    $url = "https://github.com/restic/rest-server/releases/download/v${RestServerVersion}/${zipName}"
    $zipPath = Join-Path $env:TEMP $zipName
    $extractDir = Join-Path $env:TEMP "rest-server-extract"
    Write-Host "Stahuji schválený rest-server v${RestServerVersion} (${RestServerArch}) z GitHub Releases..."
    Invoke-WebRequest -Uri $url -OutFile $zipPath -UseBasicParsing
    $actualHash = (Get-FileHash -Path $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $expectedHash) {
        Remove-Item -Force -ErrorAction SilentlyContinue $zipPath
        throw "Kontrola SHA-256 pro ${zipName} selhala! Očekáváno: ${expectedHash}, získáno: ${actualHash}. Soubor byl smazán a instalace přerušena."
    }
    Write-Host "SHA-256 ověřen (${actualHash}). Rozbaluji rest-server.exe..."
    if (Test-Path $extractDir) { Remove-Item -Recurse -Force $extractDir }
    Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force
    $found = Get-ChildItem -Path $extractDir -Filter "rest-server.exe" -Recurse | Select-Object -First 1
    if (-not $found) {
        Remove-Item -Force -ErrorAction SilentlyContinue $zipPath
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $extractDir
        throw "V archivu nebyl nalezen rest-server.exe"
    }
    $restExeTmp = Join-Path $InstallDir "rest-server.exe.new"
    Copy-Item -Path $found.FullName -Destination $restExeTmp -Force
    Move-Item -Path $restExeTmp -Destination $restExe -Force
    [IO.File]::WriteAllText($versionMarker, ($expectedMarker + "`n"), (New-Object Text.UTF8Encoding($false)))
    Remove-Item -Force $zipPath
    Remove-Item -Recurse -Force $extractDir
} else {
    Write-Host "Schválený rest-server ${releaseKey} je již nainstalován a ověřen (SHA-256=${expectedHash})."
}

# 3. Generování TLS certifikátu (vlastní certifikát s SAN IP pro VPN rozhraní)
$certPath = Join-Path $InstallDir "server.crt"
$keyPath = Join-Path $InstallDir "server.key"
$opensslExe = Find-Tool "openssl" @(
    "C:\Program Files\Git\usr\bin\openssl.exe",
    "C:\Program Files\OpenSSL-Win64\bin\openssl.exe"
)

if (-not (Test-Path $certPath) -or -not (Test-Path $keyPath)) {
    if ($opensslExe) {
        Write-Host "Generuji TLS certifikát pomocí OpenSSL ($opensslExe)..."
        & $opensslExe req -x509 -newkey rsa:4096 -sha256 -days 1825 -nodes `
            -keyout $keyPath -out $certPath `
            -subj "/CN=polarita-offsite-restic" `
            -addext "basicConstraints=critical,CA:TRUE" `
            -addext "subjectAltName=IP:${ListenIp}" `
            -addext "extendedKeyUsage=serverAuth"
        if ($LASTEXITCODE -ne 0) { throw "OpenSSL selhal při generování TLS certifikátu." }
    } elseif ($PSVersionTable.PSVersion.Major -ge 7) {
        Write-Host "OpenSSL nenalezeno — generuji certifikát přes New-SelfSignedCertificate (PowerShell 7+)..."
        $cert = New-SelfSignedCertificate `
            -Subject "CN=polarita-offsite-restic" `
            -KeyUsage CertSign,DigitalSignature,KeyEncipherment `
            -TextExtension @("2.5.29.19={critical}{text}ca=true", "2.5.29.17={text}IPAddress=${ListenIp}", "2.5.29.37={text}1.3.6.1.5.5.7.3.1") `
            -KeyAlgorithm RSA -KeyLength 4096 -HashAlgorithm SHA256 `
            -NotAfter (Get-Date).AddYears(5) `
            -KeyExportPolicy Exportable `
            -CertStoreLocation "Cert:\LocalMachine\My"
        $certPem = "-----BEGIN CERTIFICATE-----`n" + [Convert]::ToBase64String($cert.RawData, "InsertLineBreaks") + "`n-----END CERTIFICATE-----`n"
        [IO.File]::WriteAllText($certPath, $certPem, (New-Object Text.UTF8Encoding($false)))
        $rsa = [System.Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($cert)
        $keyBytes = $rsa.ExportPkcs8PrivateKey()
        $keyPem = "-----BEGIN PRIVATE KEY-----`n" + [Convert]::ToBase64String($keyBytes, "InsertLineBreaks") + "`n-----END PRIVATE KEY-----`n"
        [IO.File]::WriteAllText($keyPath, $keyPem, (New-Object Text.UTF8Encoding($false)))
        Remove-Item "Cert:\LocalMachine\My\$($cert.Thumbprint)" -Force
    } else {
        throw "Nenalezeno OpenSSL ani PowerShell 7+. Spusť skript v PowerShell 7 (pwsh) nebo nainstaluj Git for Windows / OpenSSL."
    }
}

# 4. Vygenerování přístupových údajů (HTTP bcrypt htpasswd + šifrovací heslo Restic repozitáře)
$credFile = Join-Path $InstallDir "polarita-upload-credentials.txt"
$repoEnvFile = Join-Path $InstallDir "repozitar.env"
$htpasswdFile = Join-Path $InstallDir "htpasswd"
$uploadUser = "polarita-hq"

function New-RandomSecret([int]$ByteLen) {
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $bytes = New-Object byte[] $ByteLen
    $rng.GetBytes($bytes)
    return ([Convert]::ToBase64String($bytes) -replace '[+/=]', '')
}

if (-not (Test-Path $htpasswdFile)) {
    $hashLine = $null
    $uploadPass = $null

    if ($HtpasswdLine) {
        $hashLine = $HtpasswdLine.Trim()
    } else {
        $uploadPass = New-RandomSecret 27
        $htpExe = Find-Tool "htpasswd" @("C:\Program Files\Git\usr\bin\htpasswd.exe")
        if ($htpExe) {
            $hashLine = (& $htpExe -nbB $uploadUser $uploadPass | Select-Object -First 1)
        }
        if (-not $hashLine) {
            foreach ($pyCmd in @("python", "python3", "py")) {
                $pyExe = Find-Tool $pyCmd @()
                if ($pyExe) {
                    try {
                        $out = & $pyExe -c "import sys, bcrypt; print(sys.argv[1] + ':' + bcrypt.hashpw(sys.argv[2].encode(), bcrypt.gensalt(12)).decode())" $uploadUser $uploadPass 2>$null
                        if ($LASTEXITCODE -eq 0 -and $out -and $out.StartsWith("${uploadUser}:`$2")) {
                            $hashLine = $out.Trim()
                            break
                        }
                    } catch { }
                }
            }
        }
        if (-not $hashLine) {
            $wslExe = Find-Tool "wsl" @()
            if ($wslExe) {
                try {
                    $out = & $wslExe sh -c 'if command -v htpasswd >/dev/null 2>&1; then htpasswd -nbB "$1" "$2"; elif command -v python3 >/dev/null 2>&1; then python3 -c "import sys, bcrypt; print(sys.argv[1] + \":\" + bcrypt.hashpw(sys.argv[2].encode(), bcrypt.gensalt(12)).decode())" "$1" "$2"; fi' _ $uploadUser $uploadPass 2>$null
                    if ($LASTEXITCODE -eq 0 -and $out -and $out.StartsWith("${uploadUser}:`$2")) {
                        $hashLine = $out.Trim()
                    }
                } catch { }
            }
        }
    }

    if (-not $hashLine) {
        throw "Nepodařilo se vygenerovat bcrypt hash pro htpasswd (nenalezen htpasswd ani Python bcrypt). Nainstaluj 'pip install bcrypt' nebo vygeneruj řádek na Linuxu (htpasswd -nbB polarita-hq '<HESLO>') a předej parametr -HtpasswdLine."
    }

    [IO.File]::WriteAllText($htpasswdFile, ($hashLine.Trim() + "`n"), (New-Object Text.UTF8Encoding($false)))

    $repoPass = New-RandomSecret 33
    [IO.File]::WriteAllText($repoEnvFile, ("RESTIC_PASSWORD=${repoPass}`n"), (New-Object Text.UTF8Encoding($false)))

    $credLines = @(
        "RESTIC_REPOSITORY=rest:https://${uploadUser}@${ListenIp}:${Port}/${uploadUser}/"
        "RESTIC_REST_USERNAME=${uploadUser}"
    )
    if ($uploadPass) {
        $credLines += "RESTIC_REST_PASSWORD=${uploadPass}"
    } else {
        $credLines += "RESTIC_REST_PASSWORD=<heslo použité při generování -HtpasswdLine>"
    }
    $credLines += @(
        "RESTIC_PASSWORD=${repoPass}"
        "TLS_CERT_FILE=${certPath}"
        "POZNAMKA: Uloz tyto udaje a TLS certifikat do OpenBao na polarita-hq a tento docasny soubor po prenosu smaz."
    )
    [IO.File]::WriteAllText($credFile, ($credLines -join "`r`n"), (New-Object Text.UTF8Encoding($false)))
    Write-Host "Vygenerovány údaje pro zápis do: $credFile (po uložení do OpenBao soubor smaž)."
}

# 5. Omezení oprávnění (jazykově nezávislé SID: SYSTEM a BUILTIN\Administrators)
icacls $InstallDir /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" | Out-Null
icacls $DataDir /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" | Out-Null

# 6. Windows Firewall — povolit TCP Port VÝHRADNĚ z VPN IP polarita-hq
$ruleName = "Polarita Offsite Restic REST (append-only)"
Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule `
    -DisplayName $ruleName `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalAddress $ListenIp `
    -LocalPort $Port `
    -RemoteAddress $AllowedClientIp `
    -Profile Any | Out-Null

# 7. Plánovaná úloha (SYSTEM, start při bootu) v tvrdém režimu --append-only --private-repos --tls
$taskName = "Polarita-Offsite-Restic-Server"
$argsLine = "--listen ${ListenIp}:${Port} --path `"${DataDir}`" --htpasswd-file `"${htpasswdFile}`" --tls --tls-cert `"${certPath}`" --tls-key `"${keyPath}`" --append-only --private-repos"
$action = New-ScheduledTaskAction -Execute $restExe -Argument $argsLine -WorkingDirectory $InstallDir
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 0)

Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Start-Sleep -Seconds 2

$listening = Get-NetTCPConnection -LocalAddress $ListenIp -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if (-not $listening) {
    throw "Plánovaná úloha '$taskName' se nespustila nebo nenaslouchá na ${ListenIp}:${Port}. Zkontroluj IP adresu a logy."
}

$certObj = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2($certPath)
Write-Host ""
Write-Host "HOTOVO: Append-only Restic REST server běží na https://${ListenIp}:${Port}/"
Write-Host "  Úložiště:          ${DataDir}"
Write-Host "  Certifikát (CA):   ${certPath}"
Write-Host "  Otisk (SHA-1):     $($certObj.Thumbprint)"
Write-Host "  Údaje k přenosu:   ${credFile}"
Write-Host "  Povolený klient:   ${AllowedClientIp} (Windows Firewall)"
Write-Host "  Režim:             --append-only --private-repos --tls"
Write-Host "  Ověření:           Get-ScheduledTask -TaskName '$taskName' ; Get-NetTCPConnection -LocalPort $Port -State Listen"
