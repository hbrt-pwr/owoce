# Krok 9: osobne konto bazy dla aplikacji – zasada najmniejszych uprawnień (opis: docs/hardening.md).
# Aplikacja przestaje łączyć się kontem administratora PostgreSQL. Dostaje konto owoce_app, które może tylko czytać
# i zmieniać dane (SELECT / INSERT / UPDATE / DELETE) – bez tworzenia, zmieniania i usuwania tabel, bez zakładania kont.
# Konto administratora zostaje tylko w zadaniu migracji (owoce-init), które przy każdym wdrożeniu odświeża uprawnienia.
#
# Wymaga obrazu z tą funkcją (po wdrożeniu PR z hardeningiem). Skrypt można powtarzać – za każdym razem losuje nowe
# hasło konta aplikacji (rotacja hasła). Hasło od razu trafia do sekretów Azure, nigdzie się nie wyświetla.
# Jeśli nowa wersja nie odpowiada poprawnie, skrypt sam przywraca poprzedni adres bazy.
#   powershell -ExecutionPolicy Bypass -File .\deploy\azure\9-konto-bazy.ps1          (produkcja)
#   powershell -ExecutionPolicy Bypass -File .\deploy\azure\9-konto-bazy.ps1 -Dev     (dev.owocownik.pl)
param([switch]$Dev)
. "$PSScriptRoot\config.ps1"

function New-RandomString([int]$Length) {
    # Litery i cyfry – bez znaków specjalnych, żeby hasło nie psuło adresu DATABASE_URL.
    $chars = [char[]]"abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    $bytes = New-Object byte[] $Length
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    -join ($bytes | ForEach-Object { $chars[$_ % $chars.Length] })
}

if ($Dev) { $TargetApp = $DevApp; $TargetJob = $DevJob; $Role = "owoce_dev_app" }
else { $TargetApp = $App; $TargetJob = $Job; $Role = "owoce_app" }

$Fqdn = Get-AzValue containerapp show -g $Rg -n $TargetApp --query properties.configuration.ingress.fqdn

function Test-App {
    # /healthz/ sprawdza połączenie z bazą, strona główna – odczyt tabel. Kilka prób, bo nowa rewizja startuje do minuty.
    for ($i = 1; $i -le 12; $i++) {
        Start-Sleep -Seconds 10
        try {
            $health = Invoke-RestMethod "https://$Fqdn/healthz/" -TimeoutSec 15
            $page = Invoke-WebRequest "https://$Fqdn/" -UseBasicParsing -TimeoutSec 15
            if ($health.db -eq $true -and $page.StatusCode -eq 200) { return $true }
        } catch { }
        Write-Host "   jeszcze nie gotowa ($i/12)..."
    }
    return $false
}

Write-Host "== Adres bazy z konta administratora (sekret zadania $TargetJob)"
$AdminUrl = Get-AzValue containerapp job secret show -g $Rg -n $TargetJob --secret-name database-url --query value
if ($AdminUrl -notmatch "^postgres://[^:@/]+:[^@]+@") { throw "Nieoczekiwany format adresu bazy w zadaniu $TargetJob." }
$PreviousAppUrl = Get-AzValue containerapp secret show -g $Rg -n $TargetApp --secret-name database-url --query value

$Password = New-RandomString 40
Write-Host "== Zadanie ${TargetJob}: konto $Role z nowym hasłem (DJANGO_APP_DB_USER / DJANGO_APP_DB_PASSWORD)"
Invoke-Az containerapp job secret set -g $Rg -n $TargetJob --secrets "app-db-password=$Password" -o none
Invoke-Az containerapp job update -g $Rg -n $TargetJob `
    --set-env-vars "DJANGO_APP_DB_USER=$Role" "DJANGO_APP_DB_PASSWORD=secretref:app-db-password" -o none

Write-Host "== Uruchomienie zadania (migracje + konto bazy aplikacji)"
$Execution = Get-AzValue containerapp job start -g $Rg -n $TargetJob --query name
for ($i = 1; $i -le 60; $i++) {
    Start-Sleep -Seconds 10
    $Status = Get-AzValue containerapp job execution show -g $Rg -n $TargetJob --job-execution-name $Execution --query properties.status
    if ($Status -eq "Succeeded") { break }
    if ($Status -eq "Failed") { throw "Zadanie $TargetJob nie powiodło się – aplikacja nadal używa poprzedniego konta. Logi: portal → $TargetJob → Historia wykonań." }
}
if ($Status -ne "Succeeded") { throw "Zadanie $TargetJob nie skończyło się w 10 min – aplikacja nadal używa poprzedniego konta." }

Write-Host "== Aplikacja ${TargetApp}: łączy się kontem $Role (nowa rewizja)"
$AppUrl = $AdminUrl -replace "^postgres://[^:@/]+:[^@]+@", "postgres://${Role}:$Password@"
Invoke-Az containerapp secret set -g $Rg -n $TargetApp --secrets "database-url=$AppUrl" -o none
# Sekrety czyta kontener przy starcie – zmiana zmiennej wymusza nową rewizję (stara obsługuje ruch, aż nowa wstanie).
$Stamp = Get-Date -Format "yyyyMMddHHmmss"
Invoke-Az containerapp update -g $Rg -n $TargetApp --set-env-vars "DB_ACCOUNT=$Role" "DB_ACCOUNT_CHANGED=$Stamp" -o none

Write-Host "== Sprawdzenie https://$Fqdn"
if (-not (Test-App)) {
    Write-Host "!! Aplikacja nie działa z nowym kontem – przywracam poprzedni adres bazy."
    Invoke-Az containerapp secret set -g $Rg -n $TargetApp --secrets "database-url=$PreviousAppUrl" -o none
    Invoke-Az containerapp update -g $Rg -n $TargetApp --set-env-vars "DB_ACCOUNT=poprzednie" "DB_ACCOUNT_CHANGED=$(Get-Date -Format yyyyMMddHHmmss)" -o none
    throw "Przełączenie się nie udało (aplikacja wróciła do poprzedniego konta). Logi: portal → $TargetApp → Strumień dzienników."
}
Remove-Variable Password, AppUrl, AdminUrl, PreviousAppUrl

Write-Host ""
Write-Host "Gotowe. Aplikacja łączy się kontem $Role (tylko dane). Konto administratora ma już tylko zadanie $TargetJob."
Write-Host "Sprawdzenie: panel admina → Bezpieczeństwo → Konfiguracja ochrony → „Konto bazy aplikacji”"
Write-Host "albo portal → $TargetApp → Konsola:  python manage.py db_privileges"
