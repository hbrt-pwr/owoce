# Krok 6: konfiguracja CI/CD – ochrona gałęzi main w GitHubie i logowanie GitHub Actions do Azure przez OIDC (bez haseł).
# Uruchamia właściciel repozytorium i subskrypcji; skrypt można powtarzać (istniejące rzeczy pomija albo aktualizuje).
# Wymagania: az login oraz GitHub CLI (winget install GitHub.cli, potem gh auth login).
#   powershell -ExecutionPolicy Bypass -File .\deploy\azure\6-cicd.ps1
# Nowe zasoby: tożsamość zarządzana id-owoce-github (bezpłatna). Opis: docs/ci-cd.md
param(
    # Każde wdrożenie na produkcję czeka na kliknięcie „Approve” przez właściciela repozytorium.
    [switch]$ManualApproval
)
. "$PSScriptRoot\config.ps1"

$Repo        = "hbrt-pwr/owoce"
$Environment = "production"
$Identity    = "id-owoce-github"
$Root        = (Resolve-Path "$PSScriptRoot\..\..").Path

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

if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    throw "Brak GitHub CLI. Zainstaluj: winget install GitHub.cli, otwórz nowy terminal i zaloguj się: gh auth login"
}
$RepoInfo = Invoke-Gh api "repos/$Repo" | ConvertFrom-Json
if (-not $RepoInfo.permissions.admin) { throw "Zalogowane konto GitHub nie jest administratorem repozytorium $Repo." }
$Subscription = Get-AzValue account show --query id
$Tenant       = Get-AzValue account show --query tenantId

# --- GitHub -----------------------------------------------------------------------------------------------------
Write-Host "== GitHub: środowisko $Environment (wpuszcza tylko gałąź main)"
$reviewers = @()
if ($ManualApproval) { $reviewers = @(@{ type = "User"; id = $RepoInfo.owner.id }) }
Send-GhJson PUT "repos/$Repo/environments/$Environment" @{
    reviewers = $reviewers
    deployment_branch_policy = @{ protected_branches = $false; custom_branch_policies = $true }
}
$policies = (Invoke-Gh api "repos/$Repo/environments/$Environment/deployment-branch-policies" | ConvertFrom-Json).branch_policies
if (-not ($policies | Where-Object { $_.name -eq "main" })) {
    Send-GhJson POST "repos/$Repo/environments/$Environment/deployment-branch-policies" @{ name = "main"; type = "branch" }
}
# Azure zaufa każdemu przebiegowi z tego środowiska, więc sprawdzamy, że inna gałąź na pewno do niego nie wejdzie.
$policies = @((Invoke-Gh api "repos/$Repo/environments/$Environment/deployment-branch-policies" | ConvertFrom-Json).branch_policies)
if ($policies.Count -ne 1 -or $policies[0].name -ne "main") {
    throw "Środowisko $Environment wpuszcza coś poza gałęzią main – popraw w Settings → Environments i uruchom ponownie."
}

Write-Host "== GitHub: reguła gałęzi main (PR, 2 akceptacje, CI OK, unieważnianie akceptacji po nowych commitach)"
$ruleset = [IO.File]::ReadAllText("$Root\.github\ruleset-main.json")
$name = ($ruleset | ConvertFrom-Json).name
# Dwuetapowo: w PowerShell 5.1 ConvertFrom-Json przekazuje tablicę do potoku jako jeden obiekt.
$existing = Invoke-Gh api "repos/$Repo/rulesets" | ConvertFrom-Json
$id = ($existing | Where-Object { $_.name -eq $name } | Select-Object -First 1).id
if ($id) { Send-GhJson PUT "repos/$Repo/rulesets/$id" $ruleset } else { Send-GhJson POST "repos/$Repo/rulesets" $ruleset }

Write-Host "== GitHub: wykrywanie sekretów z blokadą pusha, alerty Dependabot"
Send-GhJson PATCH "repos/$Repo" @{
    security_and_analysis = @{
        secret_scanning = @{ status = "enabled" }
        secret_scanning_push_protection = @{ status = "enabled" }
    }
}
Invoke-Gh api --method PUT "repos/$Repo/vulnerability-alerts" | Out-Null

$people = Invoke-Gh api "repos/$Repo/collaborators?per_page=100" | ConvertFrom-Json
$writers = @($people | Where-Object { $_.permissions.push })
Write-Host "   osoby z prawem zapisu: $(($writers | ForEach-Object { $_.login }) -join ', ')"
if ($writers.Count -lt 3) {
    Write-Warning "Mniej niż 3 osoby mają prawo zapisu – autor nie akceptuje własnego PR, więc nie da się zebrać 2 akceptacji."
}

# --- Azure ------------------------------------------------------------------------------------------------------
Write-Host "== Azure: tożsamość $Identity (bez hasła i bez sekretu)"
if (-not (Test-AzExists identity show -g $Rg -n $Identity)) {
    Invoke-Az identity create -g $Rg -n $Identity -l $Location -o none
}
$ClientId  = Get-AzValue identity show -g $Rg -n $Identity --query clientId
$Principal = Get-AzValue identity show -g $Rg -n $Identity --query principalId

# Repozytoria utworzone po 2026-07-15 mają w tokenie także numery właściciela i repozytorium – czytamy to z GitHuba.
$oidc = Invoke-Gh api "repos/$Repo/actions/oidc/customization/sub" | ConvertFrom-Json
if (-not $oidc.use_default) { throw "Repozytorium ma własny format subject OIDC – ten skrypt obsługuje tylko domyślny." }
$immutable = $oidc.use_immutable_subject
if ($null -eq $immutable) { $immutable = ([datetime]$RepoInfo.created_at -gt [datetime]"2026-07-15T23:59:59Z") }
if ($immutable) {
    $prefix = "repo:$($RepoInfo.owner.login)@$($RepoInfo.owner.id)/$($RepoInfo.name)@$($RepoInfo.id)"
} else {
    $prefix = "repo:$Repo"
}
$Subject = "${prefix}:environment:$Environment"
Write-Host "== Azure: zaufanie do GitHub Actions: $Subject"
$action = "create"
if (Test-AzExists identity federated-credential show -g $Rg --identity-name $Identity -n github-production) { $action = "update" }
Invoke-Az identity federated-credential $action -g $Rg --identity-name $Identity -n github-production `
    --issuer "https://token.actions.githubusercontent.com" --subject $Subject --audiences "api://AzureADTokenExchange" -o none

Write-Host "== Azure: uprawnienia (tylko do konkretnych zasobów, nie do całej grupy)"
$scope = "/subscriptions/$Subscription/resourceGroups/$Rg/providers"
Grant-Role $Principal "AcrPush"                       "$scope/Microsoft.ContainerRegistry/registries/$Acr"
Grant-Role $Principal "Container Apps Contributor"      "$scope/Microsoft.App/containerApps/$App"
Grant-Role $Principal "Container Apps Jobs Contributor" "$scope/Microsoft.App/jobs/$Job"
# Aktualizacja aplikacji i zadania wymaga prawa „join” do środowiska; ta rola na środowisku nie daje prawa jego zmiany.
Grant-Role $Principal "Container Apps Contributor"      "$scope/Microsoft.App/managedEnvironments/$CaEnv"

# --- Włączenie CD -----------------------------------------------------------------------------------------------
Write-Host "== GitHub: zmienne repozytorium (od teraz CD wdraża każdy commit na main, który przejdzie CI)"
Invoke-Gh variable set AZURE_CLIENT_ID --repo $Repo --body $ClientId | Out-Null
Invoke-Gh variable set AZURE_TENANT_ID --repo $Repo --body $Tenant | Out-Null
Invoke-Gh variable set AZURE_SUBSCRIPTION_ID --repo $Repo --body $Subscription | Out-Null

Write-Host ""
Write-Host "Gotowe. Sprawdzenie: wypchnij gałąź, otwórz PR do main i poczekaj na kontrolę CI OK."
Write-Host "Wyłączenie wdrożeń: gh variable delete AZURE_CLIENT_ID --repo $Repo"
