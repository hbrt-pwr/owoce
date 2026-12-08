# Ochrona środowiska (L7): stan zabezpieczeń w Azure + blokady adresów IP na poziomie ingressu Container Apps.
#
# Blokada w ingressie działa PRZED aplikacją (połączenie jest odrzucane przez load balancer Azure, kontener go nie widzi)
# – to warstwa sieciowa nad blokadami IP w aplikacji (panel admina → Blokady adresów IP). Używaj jej do adresów
# atakujących uporczywie. Bezpłatne. Uwaga: Container Apps pozwala mieć reguły tylko jednego typu – tu zawsze Deny.
#
# Uruchomienie (z katalogu repo, po az login):
#   powershell -ExecutionPolicy Bypass -File .\deploy\azure\8-ochrona.ps1                     # stan ochrony
#   powershell -ExecutionPolicy Bypass -File .\deploy\azure\8-ochrona.ps1 -Block 203.0.113.7  # zablokuj adres/sieć
#   powershell -ExecutionPolicy Bypass -File .\deploy\azure\8-ochrona.ps1 -Unblock blokada-203-0-113-7
#   dodaj -AppName owoce-dev, żeby działać na środowisku dev.
param(
    [string]$Block = "",
    [string]$Reason = "zablokowany recznie",
    [string]$Unblock = "",
    [string]$AppName = ""
)
. "$PSScriptRoot\config.ps1"
if (-not $AppName) { $AppName = $App }

if ($Block) {
    if ($Block -notmatch "/") { $Block = if ($Block -match ":") { "$Block/128" } else { "$Block/32" } }
    $RuleName = "blokada-" + (($Block -replace "[^0-9a-fA-F]", "-") -replace "-+", "-").Trim("-").ToLower()
    $Description = ($Reason -replace "[^\w \-\.]", "")
    Write-Host "== ${AppName}: blokada $Block w ingressie (reguła $RuleName)"
    Invoke-Az containerapp ingress access-restriction set -g $Rg -n $AppName --rule-name $RuleName `
        --ip-address $Block --action Deny --description $Description -o none
    Write-Host "Gotowe. Zdjęcie: -Unblock $RuleName"
    exit 0
}

if ($Unblock) {
    Write-Host "== ${AppName}: usunięcie reguły $Unblock"
    Invoke-Az containerapp ingress access-restriction remove -g $Rg -n $AppName --rule-name $Unblock -o none
    Write-Host "Gotowe."
    exit 0
}

Write-Host "== Ingress aplikacji $AppName (load balancer Azure, TLS, przekierowanie HTTP → HTTPS)"
Invoke-Az containerapp ingress show -g $Rg -n $AppName -o table
$Insecure = Get-AzValue containerapp show -g $Rg -n $AppName --query properties.configuration.ingress.allowInsecure
if ($Insecure -eq "true") {
    Write-Host "UWAGA: allowInsecure = true (ruch HTTP nie jest przekierowywany na HTTPS)." -ForegroundColor Yellow
    Write-Host "Naprawa: az containerapp ingress update -g $Rg -n $AppName --allow-insecure false"
} else {
    Write-Host "allowInsecure = false – HTTP jest przekierowywany na HTTPS."
}

Write-Host ""
Write-Host "== Blokady IP w ingressie"
Invoke-Az containerapp ingress access-restriction list -g $Rg -n $AppName -o table

Write-Host ""
Write-Host "== Autoskalowanie (pochłania skoki ruchu, a górna granica chroni budżet przed atakiem)"
$Min = Get-AzValue containerapp show -g $Rg -n $AppName --query properties.template.scale.minReplicas
$Max = Get-AzValue containerapp show -g $Rg -n $AppName --query properties.template.scale.maxReplicas
Write-Host "instancje: min $Min, max $Max"

Write-Host ""
Write-Host "== Ochrona w aplikacji (zmienne środowiskowe)"
$EnvVars = Get-AzValue containerapp show -g $Rg -n $AppName --query "properties.template.containers[0].env[].name"
foreach ($Var in "DJANGO_WAF", "DJANGO_RATELIMIT", "DJANGO_RATELIMIT_GLOBAL", "DJANGO_RATELIMIT_GLOBAL_WINDOW", "DJANGO_HSTS_SECONDS", "DJANGO_SESSION_IDLE_STAFF") {
    if (($EnvVars -split "\s+") -contains $Var) { Write-Host "$Var ustawiona jawnie" } else { Write-Host "$Var – wartość domyślna z settings.py" }
}

Write-Host ""
Write-Host "== Nagłówki bezpieczeństwa na żywo"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$Fqdn = Get-AzValue containerapp show -g $Rg -n $AppName --query properties.configuration.ingress.fqdn
try {
    $Response = Invoke-WebRequest -Uri "https://$Fqdn/" -UseBasicParsing -MaximumRedirection 0
    foreach ($Header in "Strict-Transport-Security", "Content-Security-Policy", "X-Frame-Options", "X-Content-Type-Options",
                         "Referrer-Policy", "Permissions-Policy", "Cross-Origin-Opener-Policy", "Cross-Origin-Resource-Policy",
                         "Cache-Control", "Server") {
        $Value = $Response.Headers[$Header]
        if ($Value) { Write-Host ("{0,-30} {1}" -f $Header, $Value) } else { Write-Host ("{0,-30} BRAK" -f $Header) -ForegroundColor Yellow }
    }
} catch {
    Write-Host "Nie udało się pobrać https://$Fqdn/ : $($_.Exception.Message)" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "Azure DDoS Protection (infrastruktura) chroni publiczny adres środowiska $CaEnv automatycznie i bezpłatnie (L3/L4)."
Write-Host "Ataki na poziomie HTTP (L7) zatrzymuje aplikacja: WAF, limity żądań i automatyczne blokady IP – patrz docs/L7-bezpieczenstwo.md."
