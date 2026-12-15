# Update to Dual Database Setup

Write-Host "🔧 Updating to Dual Database Setup..." -ForegroundColor Cyan
Write-Host ""

$envFile = "backend\.env"

if (-Not (Test-Path $envFile)) {
    Write-Host "ERROR: backend/.env not found!" -ForegroundColor Red
    Write-Host "Please copy backend/.env.example to backend/.env first" -ForegroundColor Yellow
    exit 1
}

# Read current .env
$envContent = Get-Content $envFile -Raw

# Check if already has dual database setup
if ($envContent -match "AUTH_DATABASE_URL" -and $envContent -match "APP_DATABASE_URL") {
    Write-Host "✅ Already using dual database setup!" -ForegroundColor Green
    exit 0
}

Write-Host "📝 Adding dual database configuration..." -ForegroundColor Yellow

# Require explicit connection URLs; never embed or print database passwords.
$authDb = $env:AUTH_DATABASE_URL
$appDb = $env:APP_DATABASE_URL
if ([string]::IsNullOrWhiteSpace($authDb) -or [string]::IsNullOrWhiteSpace($appDb)) {
    throw "Set AUTH_DATABASE_URL and APP_DATABASE_URL in the process environment before running this script."
}
# Comment out old DATABASE_URL
$envContent = $envContent -replace "(?m)^DATABASE_URL=", "# DATABASE_URL="

# Add new database URLs after the commented line
$newConfig = @"

# Dual Database Architecture (Updated)
# Auth Database (users, authentication)
AUTH_DATABASE_URL=$authDb
# Application Database (projects, orders, messages, etc.)
APP_DATABASE_URL=$appDb

"@

# Insert after DATABASE section
if ($envContent -match "# Database") {
    $envContent = $envContent -replace "(# Database[^\r\n]*[\r\n]+)", "`$1$newConfig"
} else {
    $envContent += $newConfig
}

# Save updated .env
$envContent | Set-Content $envFile

Write-Host ""
Write-Host "✅ Configuration updated successfully!" -ForegroundColor Green
Write-Host ""
Write-Host "New databases:" -ForegroundColor Cyan
Write-Host "  📧 AUTH: $authDb" -ForegroundColor White
Write-Host "  📊 APP:  $appDb" -ForegroundColor White
Write-Host ""
Write-Host "Next steps:" -ForegroundColor Yellow
Write-Host "  1. Stop containers: docker-compose down" -ForegroundColor White
Write-Host "  2. Remove old volume: docker volume rm 'bot trial 2_postgres_data'" -ForegroundColor White
Write-Host "  3. Start fresh: docker-compose up -d" -ForegroundColor White
Write-Host ""
Write-Host "The system will automatically create both databases!" -ForegroundColor Cyan
