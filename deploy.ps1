# Script de déploiement automatique - Plateforme MMS
# Utilisation : .\deploy.ps1

Write-Host "╔═══════════════════════════════════════════════════════════╗" -ForegroundColor Cyan
Write-Host "║   Déploiement Plateforme MMS sur Render.com 🚀           ║" -ForegroundColor Cyan
Write-Host "╚═══════════════════════════════════════════════════════════╝" -ForegroundColor Cyan
Write-Host ""

# Vérifier si Git est installé
Write-Host "✓ Vérification de Git..." -ForegroundColor Green
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Host "✗ Git n'est pas installé. Allez sur https://git-scm.com" -ForegroundColor Red
    exit 1
}
Write-Host "✓ Git trouvé : $(git --version)" -ForegroundColor Green
Write-Host ""

# Dossier courant
$repoPath = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $repoPath

Write-Host "📂 Dossier : $repoPath" -ForegroundColor Yellow
Write-Host ""

# Vérifier si le repository est initialisé
if (-not (Test-Path ".git")) {
    Write-Host "⚠️  Repository Git non trouvé. Initialisation..." -ForegroundColor Yellow
    git init
    git add .
    git commit -m "Initial commit - MMS Visualisateur Platform"
} else {
    Write-Host "✓ Repository Git trouvé" -ForegroundColor Green
}

# Demander le nom d'utilisateur GitHub
Write-Host ""
$githubUsername = Read-Host "📧 Entrez votre nom d'utilisateur GitHub"
if ([string]::IsNullOrWhiteSpace($githubUsername)) {
    Write-Host "✗ Nom d'utilisateur requis" -ForegroundColor Red
    exit 1
}

# Vérifier si le remote existe
$remoteUrl = git config --get remote.origin.url
if ([string]::IsNullOrWhiteSpace($remoteUrl)) {
    Write-Host "⚠️  Remote GitHub non configuré. Configuration..." -ForegroundColor Yellow
    $repoUrl = "https://github.com/$githubUsername/plateforme-mms.git"
    git remote add origin $repoUrl
    Write-Host "✓ Remote configuré : $repoUrl" -ForegroundColor Green
} else {
    Write-Host "✓ Remote déjà configuré : $remoteUrl" -ForegroundColor Green
}

# Pousser vers GitHub
Write-Host ""
Write-Host "📤 Poussée vers GitHub..." -ForegroundColor Cyan
git add -A
git commit -m "Mise à jour - $(Get-Date -Format 'dd/MM/yyyy HH:mm')" -ErrorAction SilentlyContinue
git branch -M main
git push -u origin main

if ($LASTEXITCODE -eq 0) {
    Write-Host "✓ Code poussé avec succès sur GitHub" -ForegroundColor Green
} else {
    Write-Host "⚠️  Erreur lors de la poussée" -ForegroundColor Yellow
}

# Instructions finales
Write-Host ""
Write-Host "╔═══════════════════════════════════════════════════════════╗" -ForegroundColor Green
Write-Host "║              ✓ PRÊT POUR RENDER.COM 🚀                   ║" -ForegroundColor Green
Write-Host "╚═══════════════════════════════════════════════════════════╝" -ForegroundColor Green
Write-Host ""
Write-Host "📋 ÉTAPES FINALES :" -ForegroundColor Cyan
Write-Host ""
Write-Host "1️⃣  Allez sur https://dashboard.render.com" -ForegroundColor White
Write-Host "2️⃣  Cliquez 'New +' → 'Web Service'" -ForegroundColor White
Write-Host "3️⃣  Sélectionnez votre repository : plateforme-mms" -ForegroundColor White
Write-Host "4️⃣  Laissez les paramètres par défaut (config automatique)" -ForegroundColor White
Write-Host "5️⃣  Cliquez 'Create Web Service'" -ForegroundColor White
Write-Host ""
Write-Host "🎉 Après 2-3 minutes, votre plateforme sera en ligne !" -ForegroundColor Yellow
Write-Host ""
Write-Host "Repository GitHub : https://github.com/$githubUsername/plateforme-mms" -ForegroundColor Cyan
Write-Host "URL finale : https://plateforme-mms.onrender.com" -ForegroundColor Green
Write-Host ""
