# Krok 6: konfiguracja CI/CD – środowiska GitHuba (development, production) i logowanie GitHub Actions do Azure
# przez OIDC (bez haseł). Uruchamia właściciel repozytorium i subskrypcji; skrypt można powtarzać.
# Wymagania: az login oraz GitHub CLI (winget install GitHub.cli, potem gh auth login).
# Środowisko dev musi już istnieć (7-dev.ps1) – bez niego skrypt konfiguruje tylko produkcję, a CD nic nie wdroży.
#   powershell -ExecutionPolicy Bypass -File .\deploy\azure\6-cicd.ps1
# Nowe zasoby: tożsamości zarządzane id-owoce-github i id-owoce-github-dev (bezpłatne). Opis: docs/ci-cd.md
param(
    # Produkcja bez zgody właściciela – każdy udany przebieg dev od razu idzie dalej na owocownik.pl.
    [switch]$NoApproval,
    # Nadpisuje regułę gałęzi main plikiem .github/ruleset-main.json (2 akceptacje PR!). Domyślnie reguły nie rusza.
    [switch]$Ruleset
)
. "$PSScriptRoot\config.ps1"

$Repo     = "hbrt-pwr/owoce"
$Identity = "id-owoce-github"
$Root     = (Resolve-Path "$PSScriptRoot\..\..").Path

function Invoke-Gh {
    $out = & gh @args
    if ($LASTEXITCODE -ne 0) { throw "Polecenie gh zakończyło się błędem (kod $LASTEXITCODE): gh $($args -join ' ')" }
    return ($out | Out-String).Trim()
}

function Send-GhJson([string]$Method, [string]$Path, $Body) {
    # Treść przez plik: PowerShell 5.1 psuje cudzysłowy w argumentach programów zewnętrznych.
    $file = [IO.Path]::GetTempFileName()
    try {
        $json = if ($Body -is [string]) { $Body } else { ConvertTo-Json $Body -Depth 10 }
        [IO.File]::WriteAllText($file, $json, (New-Object Text.UTF8Encoding($false)))
        Invoke-Gh api --method $Method $Path --input $file | Out-Null
    } finally { Remove-Item $file -Force }
}

function Set-GhEnvironment([string]$Name, $Reviewers) {
    # Środowisko wpuszcza wyłącznie gałąź main – Azure ufa każdemu przebiegowi z tego środowiska.
    Send-GhJson PUT "repos/$Repo/environments/$Name" @{
        reviewers = $Reviewers
        deployment_branch_policy = @{ protected_branches = $false; custom_branch_policies = $true }
    }
    $policies = (Invoke-Gh api "repos/$Repo/environments/$Name/deployment-branch-policies" | ConvertFrom-Json).branch_policies
    if (-not ($policies | Where-Object { $_.name -eq "main" })) {
        Send-GhJson POST "repos/$Repo/environments/$Name/deployment-branch-policies" @{ name = "main"; type = "branch" }
    }
    $policies = @((Invoke-Gh api "repos/$Repo/environments/$Name/deployment-branch-policies" | ConvertFrom-Json).branch_policies)
    if ($policies.Count -ne 1 -or $policies[0].name -ne "main") {
        throw "Środowisko $Name wpuszcza coś poza gałęzią main – popraw w Settings → Environments i uruchom ponownie."
    }
}

function Set-GithubIdentity([string]$Name, [string]$Environment) {
    # Tożsamość zarządzana bez hasła; Azure wydaje jej token tylko dla przebiegów z podanego środowiska GitHuba.
    if (-not (Test-AzExists identity show -g $Rg -n $Name)) {
        Invoke-Az identity create -g $Rg -n $Name -l $Location -o none
    }
    $subject = "${SubjectPrefix}:environment:$Environment"
    $cred = "github-$Environment"
    Write-Host "   $Name ufa: $subject"
    $action = "create"
    if (Test-AzExists identity federated-credential show -g $Rg --identity-name $Name -n $cred) { $action = "update" }
    Invoke-Az identity federated-credential $action -g $Rg --identity-name $Name -n $cred `
        --issuer "https://token.actions.githubusercontent.com" --subject $subject --audiences "api://AzureADTokenExchange" -o none
    return [pscustomobject]@{
        ClientId  = Get-AzValue identity show -g $Rg -n $Name --query clientId
        Principal = Get-AzValue identity show -g $Rg -n $Name --query principalId
    }
}

if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    throw "Brak GitHub CLI. Zainstaluj: winget install GitHub.cli, otwórz nowy terminal i zaloguj się: gh auth login"
}
$RepoInfo = Invoke-Gh api "repos/$Repo" | ConvertFrom-Json
if (-not $RepoInfo.permissions.admin) { throw "Zalogowane konto GitHub nie jest administratorem repozytorium $Repo." }
$Subscription = Get-AzValue account show --query id
$Tenant       = Get-AzValue account show --query tenantId
$HasDev = Test-AzExists containerapp show -g $Rg -n $DevApp
if ($HasDev -and -not (Test-AzExists containerapp job show -g $Rg -n $DevJob)) { throw "Brak zadania $DevJob – uruchom ponownie 7-dev.ps1." }

# --- GitHub -----------------------------------------------------------------------------------------------------
if ($HasDev) {
    Write-Host "== GitHub: środowisko development (tylko gałąź main, bez zgody – każdy merge trafia na $DevDomain)"
    Set-GhEnvironment "development" @()
} else {
    Write-Warning "Brak aplikacji $DevApp – pomijam środowisko development. Najpierw uruchom .\deploy\azure\7-dev.ps1."
}

$reviewers = @()
if ($NoApproval) {
    Write-Host "== GitHub: środowisko production (tylko gałąź main, BEZ zgody – po dev wdraża od razu)"
} else {
    Write-Host "== GitHub: środowisko production (tylko gałąź main, wdrożenie czeka na zgodę $($RepoInfo.owner.login))"
    $reviewers = @(@{ type = "User"; id = $RepoInfo.owner.id })
}
Set-GhEnvironment "production" $reviewers

if ($Ruleset) {
    Write-Host "== GitHub: reguła gałęzi main z .github/ruleset-main.json (PR, 2 akceptacje, CI OK)"
    $rulesetJson = [IO.File]::ReadAllText("$Root\.github\ruleset-main.json")
    $name = ($rulesetJson | ConvertFrom-Json).name
    # Dwuetapowo: w PowerShell 5.1 ConvertFrom-Json przekazuje tablicę do potoku jako jeden obiekt.
    $existing = Invoke-Gh api "repos/$Repo/rulesets" | ConvertFrom-Json
    $id = ($existing | Where-Object { $_.name -eq $name } | Select-Object -First 1).id
    if ($id) { Send-GhJson PUT "repos/$Repo/rulesets/$id" $rulesetJson } else { Send-GhJson POST "repos/$Repo/rulesets" $rulesetJson }
    $people = Invoke-Gh api "repos/$Repo/collaborators?per_page=100" | ConvertFrom-Json
    $writers = @($people | Where-Object { $_.permissions.push })
    Write-Host "   osoby z prawem zapisu: $(($writers | ForEach-Object { $_.login }) -join ', ')"
    if ($writers.Count -lt 3) {
        Write-Warning "Mniej niż 3 osoby mają prawo zapisu – autor nie akceptuje własnego PR, więc nie da się zebrać 2 akceptacji."
    }
} else {
    Write-Host "== GitHub: reguły gałęzi main nie zmieniam (pełna konfiguracja z pliku: -Ruleset)"
}

Write-Host "== GitHub: wykrywanie sekretów z blokadą pusha, alerty Dependabot"
Send-GhJson PATCH "repos/$Repo" @{
    security_and_analysis = @{
        secret_scanning = @{ status = "enabled" }
        secret_scanning_push_protection = @{ status = "enabled" }
    }
}
Invoke-Gh api --method PUT "repos/$Repo/vulnerability-alerts" | Out-Null

# --- Azure ------------------------------------------------------------------------------------------------------
# Repozytoria utworzone po 2026-07-15 mają w tokenie także numery właściciela i repozytorium – czytamy to z GitHuba.
$oidc = Invoke-Gh api "repos/$Repo/actions/oidc/customization/sub" | ConvertFrom-Json
if (-not $oidc.use_default) { throw "Repozytorium ma własny format subject OIDC – ten skrypt obsługuje tylko domyślny." }
$immutable = $oidc.use_immutable_subject
if ($null -eq $immutable) { $immutable = ([datetime]$RepoInfo.created_at -gt [datetime]"2026-07-15T23:59:59Z") }
if ($immutable) {
    $SubjectPrefix = "repo:$($RepoInfo.owner.login)@$($RepoInfo.owner.id)/$($RepoInfo.name)@$($RepoInfo.id)"
} else {
    $SubjectPrefix = "repo:$Repo"
}
$scope = "/subscriptions/$Subscription/resourceGroups/$Rg/providers"
$AcrScope = "$scope/Microsoft.ContainerRegistry/registries/$Acr"
# Aktualizacja aplikacji i zadania wymaga prawa „join” do środowiska; ta rola na środowisku nie daje prawa jego zmiany.
$EnvScope = "$scope/Microsoft.App/managedEnvironments/$CaEnv"

# Dwie tożsamości: przebieg ze środowiska development nie ma żadnych uprawnień do produkcji.
Write-Host "== Azure: tożsamość produkcji $Identity (tylko owoce i owoce-init)"
$ProdId = Set-GithubIdentity $Identity "production"
Grant-Role $ProdId.Principal "AcrPush"                         $AcrScope
Grant-Role $ProdId.Principal "Container Apps Contributor"      "$scope/Microsoft.App/containerApps/$App"
Grant-Role $ProdId.Principal "Container Apps Jobs Contributor" "$scope/Microsoft.App/jobs/$Job"
Grant-Role $ProdId.Principal "Container Apps Contributor"      $EnvScope

if ($HasDev) {
    Write-Host "== Azure: tożsamość dev $DevIdentity (tylko $DevApp, $DevJob i wysyłanie obrazów do ACR)"
    $DevId = Set-GithubIdentity $DevIdentity "development"
    Grant-Role $DevId.Principal "AcrPush"                         $AcrScope
    Grant-Role $DevId.Principal "Container Apps Contributor"      "$scope/Microsoft.App/containerApps/$DevApp"
    Grant-Role $DevId.Principal "Container Apps Jobs Contributor" "$scope/Microsoft.App/jobs/$DevJob"
    Grant-Role $DevId.Principal "Container Apps Contributor"      $EnvScope
}

# --- Włączenie CD -----------------------------------------------------------------------------------------------
Write-Host "== GitHub: zmienne repozytorium"
Invoke-Gh variable set AZURE_CLIENT_ID --repo $Repo --body $ProdId.ClientId | Out-Null
Invoke-Gh variable set AZURE_TENANT_ID --repo $Repo --body $Tenant | Out-Null
Invoke-Gh variable set AZURE_SUBSCRIPTION_ID --repo $Repo --body $Subscription | Out-Null
if ($HasDev) {
    # Od tej chwili CD wdraża każdy commit na main, który przejdzie CI: najpierw dev, potem (po zgodzie) produkcję.
    Invoke-Gh variable set AZURE_DEV_CLIENT_ID --repo $Repo --body $DevId.ClientId | Out-Null
}

Write-Host ""
if ($HasDev) {
    Write-Host "Gotowe. Merge do main → CI → $DevDomain → zgoda w zakładce Actions → owocownik.pl."
} else {
    Write-Host "Produkcja skonfigurowana, ale bez środowiska dev CD niczego nie wdroży (uruchom 7-dev.ps1 i ten skrypt ponownie)."
}
Write-Host "Wyłączenie wdrożeń: gh variable delete AZURE_DEV_CLIENT_ID --repo $Repo"
