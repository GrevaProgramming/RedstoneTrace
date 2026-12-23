param(
    [string]$PrismDir = "",
    [string]$ClientIntermediaryJar = "",
    [string]$OutJar = ""
)

$ErrorActionPreference = "Stop"
$ModRoot = $PSScriptRoot

# 1. Resolve JDK tools (javac, jar)
function Find-JdkTool {
    param([string]$ToolName)
    $cmd = Get-Command $ToolName -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @()
    if ($env:JAVA_HOME) { $candidates += (Join-Path $env:JAVA_HOME "bin\$ToolName") }
    $globs = @(
        "C:\Program Files\Eclipse Adoptium\jdk-*\bin\$ToolName",
        "C:\Program Files\Java\jdk-*\bin\$ToolName",
        "C:\Program Files\Microsoft\jdk-*\bin\$ToolName",
        "C:\Program Files\Amazon Corretto\jdk*\bin\$ToolName",
        "C:\Program Files\BellSoft\LibericaJDK-*\bin\$ToolName",
        "C:\Program Files\Semeru\jdk-*\bin\$ToolName",
        "C:\Program Files\Zulu\zulu-*\bin\$ToolName"
    )
    foreach ($g in $globs) {
        $candidates += (Get-Item $g -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -ExpandProperty FullName)
    }
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return $null
}

$javacExe = Find-JdkTool "javac.exe"
$jarExe = Find-JdkTool "jar.exe"
if (-not $javacExe -or -not $jarExe) {
    throw "JDK 21 'javac.exe' and 'jar.exe' not found. Install JDK 21 or set JAVA_HOME."
}

# 2. Resolve PrismLauncher root
if (-not $PrismDir) {
    if ($env:PRISM_DIR) { $PrismDir = $env:PRISM_DIR }
    elseif ($env:APPDATA -and (Test-Path (Join-Path $env:APPDATA "PrismLauncher"))) {
        $PrismDir = Join-Path $env:APPDATA "PrismLauncher"
    }
}
if (-not $PrismDir -or -not (Test-Path (Join-Path $PrismDir "libraries"))) {
    throw "PrismLauncher libraries directory not found. Pass -PrismDir <path> or set PRISM_DIR."
}
$LibsDir = Join-Path $PrismDir "libraries"

function Find-LatestJar {
    param([string]$Filter, [string]$ExcludePattern = "")
    $items = Get-ChildItem -Path $LibsDir -Recurse -Filter $Filter -File -ErrorAction SilentlyContinue
    if ($ExcludePattern) {
        $items = $items | Where-Object { $_.Name -notmatch $ExcludePattern }
    }
    $picked = $items | Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $picked) {
        throw "Required library '$Filter' not found under $LibsDir."
    }
    return $picked.FullName
}

$spongeMixin = Find-LatestJar -Filter "sponge-mixin-*.jar"
$fabricLoader = Find-LatestJar -Filter "fabric-loader-*.jar"
$lwjgl = Find-LatestJar -Filter "lwjgl-3.*.jar" -ExcludePattern "natives"
$lwjglGl = Find-LatestJar -Filter "lwjgl-opengl-3.*.jar" -ExcludePattern "natives"

# 3. Resolve Minecraft 1.21.1 client-intermediary.jar
if (-not $ClientIntermediaryJar) {
    $ClientIntermediaryJar = $env:MC_CLIENT_INTERMEDIARY_JAR
}
if (-not $ClientIntermediaryJar) {
    $searchRoots = @()
    if ($env:MC_INSTANCE_DIR) { $searchRoots += $env:MC_INSTANCE_DIR }
    if ($PrismDir -and (Test-Path (Join-Path $PrismDir "instances"))) {
        $searchRoots += (Join-Path $PrismDir "instances")
    }
    foreach ($root in $searchRoots) {
        $found = Get-ChildItem -Path $root -Recurse -Filter "client-intermediary.jar" -File -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -match "minecraft-1\.21\.1-" } |
            Sort-Object FullName -Descending |
            Select-Object -First 1
        if ($found) {
            $ClientIntermediaryJar = $found.FullName
            break
        }
    }
}
if (-not $ClientIntermediaryJar -or -not (Test-Path $ClientIntermediaryJar)) {
    throw "Minecraft 1.21.1 client-intermediary.jar not found. Pass -ClientIntermediaryJar <path> or set MC_CLIENT_INTERMEDIARY_JAR."
}

$classpath = (@($spongeMixin, $lwjgl, $lwjglGl, $fabricLoader, $ClientIntermediaryJar) -join ";")

# 4. Build cleanly
$buildDir = Join-Path $ModRoot "build"
$classesDir = Join-Path $buildDir "classes"
if (Test-Path $buildDir) { Remove-Item $buildDir -Recurse -Force }
New-Item -ItemType Directory -Path $classesDir -Force | Out-Null

$sourcesFile = Join-Path $buildDir "sources.txt"
$javaFiles = Get-ChildItem (Join-Path $ModRoot "src\main\java") -Recurse -Filter "*.java" | Sort-Object FullName
$quotedSources = $javaFiles | ForEach-Object { '"' + ($_.FullName -replace '\\', '/') + '"' }
[System.IO.File]::WriteAllLines($sourcesFile, $quotedSources, [System.Text.UTF8Encoding]::new($false))

Write-Host "Compiling $($javaFiles.Count) pure-telemetry source files..."
& $javacExe -encoding UTF-8 --release 21 -proc:none -cp $classpath -d $classesDir "@$sourcesFile"
if ($LASTEXITCODE -ne 0) {
    throw "javac failed with exit code $LASTEXITCODE"
}

Copy-Item (Join-Path $ModRoot "src\main\resources\*") -Destination $classesDir -Recurse -Force

if (-not $OutJar) {
    $OutJar = Join-Path $buildDir "redstonetrace-probe-1.0.0.jar"
}
& $jarExe cf $OutJar -C $classesDir .
if ($LASTEXITCODE -ne 0) {
    throw "jar failed with exit code $LASTEXITCODE"
}

Write-Host "BUILD_OK: $OutJar"
