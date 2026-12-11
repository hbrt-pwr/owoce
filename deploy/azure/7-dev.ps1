# Krok 7: środowisko deweloperskie (dev.owocownik.pl) – tu CD wdraża każdy merge do main przed produkcją.
# Korzysta z istniejącego środowiska Container Apps (ten sam adres IP), rejestru, Storage i serwera PostgreSQL.
# Nowe: aplikacja owoce-dev (minimum 0 instancji), zadanie owoce-dev-init, baza owoce_dev na tym samym serwerze,
# kontener zdjęć media-dev i osobne sekrety. Koszt: zwykle 0–3 USD/mies. (płatne tylko, gdy ktoś korzysta z dev).
# Uruchamia użytkownik (losuje nowy DJANGO_SECRET_KEY dla dev); skrypt można powtarzać.
#   powershell -ExecutionPolicy Bypass -File .\deploy\azure\7-dev.ps1
# Potem: 4-domena.ps1 -Domain dev.owocownik.pl -AppName owoce-dev oraz 6-cicd.ps1 (GitHub + OIDC dla dev). Opis: docs/ci-cd.md
. "$PSScriptRoot\config.ps1"

function New-RandomString([int]$Length) {
    $chars = [char[]]"abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    $bytes = New-Object byte[] $Length
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    -join ($bytes | ForEach-Object { $chars[$_ % $chars.Length] })
}

Write-Host "== Sprawdzenie wspólnych zasobów (krok 1 i 2 muszą być wykonane)"
foreach ($check in @(
        @("containerapp", "env", "show", "-g", $Rg, "-n", $CaEnv),
        @("acr", "show", "-g", $Rg, "-n", $Acr),
        @("storage", "account", "show", "-g", $Rg, "-n", $Storage),
        @("containerapp", "show", "-g", $Rg, "-n", $App))) {
    if (-not (Test-AzExists @check)) { throw "Brak zasobu: az $($check -join ' ')" }
}
$Servers = Get-AzValue postgres flexible-server list -g $Rg --query "[].name"
$PgServer = $Servers -split "\s+" | Where-Object { $_ -like "$Pg-*" } | Select-Object -First 1
if (-not $PgServer) { throw "Nie znaleziono serwera bazy $Pg-* w grupie $Rg." }
$PgState = Get-AzValue postgres flexible-server show -g $Rg -n $PgServer --query state
if ($PgState -ne "Ready") { throw "Serwer bazy $PgServer ma stan '$PgState' – uruchom najpierw .\deploy\azure\wznow.ps1." }

Write-Host "== Baza $DevDb na serwerze $PgServer (osobna baza, ten sam serwer – bez dodatkowych kosztów)"
$Dbs = Get-AzValue postgres flexible-server db list -g $Rg -s $PgServer --query "[].name"
if (-not (($Dbs -split "\s+") -contains $DevDb)) {
    Invoke-Az postgres flexible-server db create -g $Rg -s $PgServer -n $DevDb -o none
}

Write-Host "== Storage $Storage – kontener '$DevMedia' na zdjęcia z dev (produkcyjny 'media' zostaje nietknięty)"
Invoke-Az storage container-rm create --storage-account $Storage -g $Rg -n $DevMedia --public-access blob -o none
$StorageId = Get-AzValue storage account show -g $Rg -n $Storage --query id
$AcrId = Get-AzValue acr show -n $Acr --query id

# Jak w kroku 1, ale z własnym kontenerem zdjęć. Bez EMAIL_* – maile z dev (np. link aktywacji konta) trafiają
# tylko do logów aplikacji, nie do prawdziwych skrzynek.
$CommonEnv = @("DJANGO_DEBUG=0", "DJANGO_RATELIMIT=1", "AZURE_ACCOUNT_NAME=$Storage", "AZURE_CONTAINER=$DevMedia")
$Placeholder = "mcr.microsoft.com/k8se/quickstart:latest"

Write-Host "== Aplikacja ${DevApp}: ingress HTTPS, 0-$DevMaxReplicas instancji (bez ruchu śpi)"
if (-not (Test-AzExists containerapp show -g $Rg -n $DevApp)) {
    Invoke-AzRetry containerapp create -g $Rg -n $DevApp --environment $CaEnv `
        --image $Placeholder --system-assigned `
        --ingress external --target-port 8000 --transport auto `
        --cpu $Cpu --memory $Memory `
        --min-replicas 0 --max-replicas $DevMaxReplicas `
        --scale-rule-name http-rule --scale-rule-type http --scale-rule-http-concurrency $HttpConcurrency `
        --env-vars @CommonEnv "GUNICORN_WORKERS=2" "DJANGO_ALLOWED_HOSTS=localhost" -o none
}
Grant-Role (Get-AzValue containerapp show -g $Rg -n $DevApp --query identity.principalId) "AcrPull" $AcrId
Invoke-AzRetry containerapp registry set -g $Rg -n $DevApp --server "$Acr.azurecr.io" --identity system -o none
$Fqdn = Get-AzValue containerapp show -g $Rg -n $DevApp --query properties.configuration.ingress.fqdn

Write-Host "== Zadanie ${DevJob}: migracje bazy $DevDb (uruchamia je CD przed każdym wdrożeniem na dev)"
if (-not (Test-AzExists containerapp job show -g $Rg -n $DevJob)) {
    Invoke-AzRetry containerapp job create -g $Rg -n $DevJob --environment $CaEnv `
        --trigger-type Manual --replica-timeout 900 --replica-retry-limit 0 --parallelism 1 --replica-completion-count 1 `
        --image $Placeholder --mi-system-assigned `
        --cpu $Cpu --memory $Memory `
        --command "python" --args "manage.py" "init_db" `
        --env-vars @CommonEnv -o none
}
Grant-Role (Get-AzValue containerapp job show -g $Rg -n $DevJob --query identity.principalId) "AcrPull" $AcrId
Invoke-AzRetry containerapp job registry set -g $Rg -n $DevJob --server "$Acr.azurecr.io" --identity system -o none

Write-Host "== Uprawnienia: aplikacja i zadanie dev zapisują zdjęcia w Storage swoją tożsamością (bez klucza)"
Grant-Role (Get-AzValue containerapp show -g $Rg -n $DevApp --query identity.principalId) "Storage Blob Data Contributor" $StorageId
Grant-Role (Get-AzValue containerapp job show -g $Rg -n $DevJob --query identity.principalId) "Storage Blob Data Contributor" $StorageId

Write-Host "== Sekrety dev: nowy DJANGO_SECRET_KEY, adres bazy $DevDb (nic nie jest wyświetlane ani zapisywane)"
# Konto bazy to to samo konto administratora co na produkcji (krok 2) – inna baza na tym samym serwerze.
# Bierzemy je z sekretu zadania migracji: sama aplikacja po kroku 9 łączy się już ograniczonym kontem owoce_app.
# Hasło składa się tylko z liter i cyfr, więc bezpiecznie przechodzi przez az.cmd.
$ProdUrl = Get-AzValue containerapp job secret show -g $Rg -n $Job --secret-name database-url --query value
# ${...}, bo w PowerShellu „?” może być częścią nazwy zmiennej ("$DevDb?" to pusta zmienna DevDb?).
$DevUrl = $ProdUrl -replace "/${PgDb}\?", "/${DevDb}?"
if ($DevUrl -eq $ProdUrl -or $DevUrl -notmatch "/$DevDb\?") { throw "Nieoczekiwany format adresu bazy produkcji – nie ustawiam sekretów dev." }
$SecretKey = New-RandomString 64
$Secrets = @("django-secret-key=$SecretKey", "database-url=$DevUrl")
$SecretEnv = @("DJANGO_SECRET_KEY=secretref:django-secret-key", "DATABASE_URL=secretref:database-url")
Invoke-Az containerapp secret set -g $Rg -n $DevApp --secrets @Secrets -o none
Invoke-Az containerapp job secret set -g $Rg -n $DevJob --secrets @Secrets -o none
Invoke-AzRetry containerapp job update -g $Rg -n $DevJob --set-env-vars @SecretEnv -o none
Remove-Variable ProdUrl, DevUrl, SecretKey, Secrets

Write-Host "== Django akceptuje adresy $DevDomain i $Fqdn"
# Obraz aplikacji podmieni dopiero pierwsze wdrożenie z CD (po migracjach).
Invoke-AzRetry containerapp update -g $Rg -n $DevApp --set-env-vars @SecretEnv `
    "DJANGO_ALLOWED_HOSTS=$DevDomain,$Fqdn" "DJANGO_CSRF_TRUSTED_ORIGINS=https://$DevDomain,https://$Fqdn" -o none

Write-Host ""
Write-Host "Gotowe. Adres techniczny dev: https://$Fqdn (aplikacja zacznie działać po pierwszym wdrożeniu z CD)."
Write-Host "Następne kroki:"
Write-Host "  0. po pierwszym wdrożeniu na dev: .\deploy\azure\9-konto-bazy.ps1 -Dev (osobne konto bazy aplikacji)"
Write-Host "  1. powershell -ExecutionPolicy Bypass -File .\deploy\azure\4-domena.ps1 -Domain $DevDomain -AppName $DevApp"
Write-Host "  2. powershell -ExecutionPolicy Bypass -File .\deploy\azure\6-cicd.ps1"
