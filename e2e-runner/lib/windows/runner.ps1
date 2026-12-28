param(
    [Parameter(HelpMessage='url to download the exe for app to test, in case we want to test an specific build')]
    $pdUrl="",
    [Parameter(HelpMessage='path to the executable of the application to be tested')]
    $pdPath="",
    [Parameter(Mandatory,HelpMessage='folder on target host where assets are copied')]
    $targetFolder,
    [Parameter(HelpMessage='Results folder')]
    $resultsFolder="results",
    [Parameter(HelpMessage = 'Base Repository Fork')]
    [string]$fork = "podman-desktop",
    [Parameter(HelpMessage = 'Base Repo Branch')]
    [string]$branch = "main",
    [Parameter(HelpMessage = 'Base Repository name')]
    [string]$repo = "podman-desktop",
    [Parameter(HelpMessage = 'Application display name')]
    [string]$appName = "Podman Desktop",
    [Parameter(HelpMessage = 'Git provider base URL')]
    [string]$gitProviderUrl = "https://github.com",
    [Parameter(HelpMessage = 'Extension repo')]
    [string]$extRepo = "",
    [Parameter(HelpMessage = 'Extension Fork')]
    [string]$extFork = "",
    [Parameter(HelpMessage = 'Extension Branch')]
    [string]$extBranch = "",
    [Parameter(HelpMessage = 'Npm Target to run')]
    [string]$npmTarget = "test:e2e",
    [Parameter(HelpMessage = 'Run Extension Tests - 0/false')]
    $extTests='0',
    [Parameter(HelpMessage = 'Podman Installation path - bin directory')]
    [string]$podmanPath = "",
    [Parameter(HelpMessage = 'Initialize podman machine, default is 0/false')]
    $initialize='0',
    [Parameter(HelpMessage = 'Start Podman machine, default is 0/false')]
    $start='0',
    [Parameter(HelpMessage = 'Podman machine rootful flag, default 0/false')]
    $rootful='0',
    [Parameter(HelpMessage = 'Podman machine user-mode-networking flag, default 0/false')]
    $userNetworking='0',
    [Parameter(HelpMessage = 'Environmental variables to be passed from the CI into a script, tests parameterization')]
    $envVars='',
    [Parameter(HelpMessage = 'Environmental variable to define custom podman Provider')]
    [string]$podmanProvider='',
    [Parameter(HelpMessage = 'Path to a secret file')]
    [string]$secretFile='',
    [Parameter(HelpMessage = 'Scripts file names available on the image to execute, under scripts folder, divided with comma')]
    $scriptPaths='',
    [Parameter(HelpMessage = 'Save traces in test artifacts, default is 1/true')]
    $saveTraces='1',
    [Parameter(HelpMessage = 'Run tests as admin')]
    $runAsAdmin = '0',
    [Parameter(HelpMessage = 'Podman download URL for installation (supports .zip/.exe/.msi or GitHub Actions artifact archive_download_url; the latter requires GITHUB_TOKEN via secret-file)')]
    [string]$podmanDownloadUrl = "",
    [Parameter(HelpMessage = 'Install WSL on Windows, default is 0/false')]
    $installWSL = '0',
    [Parameter(HelpMessage = 'Print all script parameters, default is 0/false')]
    $debugScript = '0',
    [Parameter(HelpMessage = 'Node.js version to install (e.g. v24.21.0)')]
    [string]$nodeVersion = "v24.21.0",
    [Parameter(HelpMessage = 'pnpm version to install (e.g. 12)')]
    [string]$pnpmVersion = "12"
)

# Map display name to installation slug
$appNameSlugMap = @{
    "Red Hat build of Podman Desktop" = "rh-podman-desktop"
    "Podman Desktop"                  = "podman-desktop"
    "Kaiden"                          = "kaiden"
}
if ($appNameSlugMap.ContainsKey($appName)) {
    $appNameSlug = $appNameSlugMap[$appName]
} else {
    $appNameSlug = $appName.ToLower().Replace(' ', '-')
}

# Program Versions
$gitVersion = '2.42.0.2'

$global:scriptEnvVars = @()
$global:envVarDefs = @()

# Source common functions
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
. "$scriptDir\windows\common\common.ps1"

function Download-File {
    param (
        [string]$Uri,
        [string]$OutFile,
        [string]$Token = ''
    )
    # Prefer GITHUB_TOKEN from the environment (secret-file → Load-Secrets).
    # Only attach it for github.com / api.github.com.
    if ([string]::IsNullOrWhiteSpace($Token)) {
        $Token = $env:GITHUB_TOKEN
    }
    $useToken = (-not [string]::IsNullOrWhiteSpace($Token)) -and ($Uri -match '^https://(api\.)?github\.com/')
    if ($useToken) {
        $headers = @{
            Authorization = "Bearer $Token"
            Accept = "application/vnd.github+json"
            'X-GitHub-Api-Version' = '2022-11-28'
        }
        Invoke-WebRequest -Uri $Uri -Headers $headers -OutFile $OutFile
    } else {
        Invoke-WebRequest -Uri $Uri -OutFile $OutFile
    }
}

# Debug output
if ($debugScript -eq "1") {
    Write-Host "DEBUG: Script parameters:"
    Write-Host "pdUrl=$pdUrl"
    Write-Host "pdPath=$pdPath"
    Write-Host "targetFolder=$targetFolder"
    Write-Host "resultsFolder=$resultsFolder"
    Write-Host "fork=$fork"
    Write-Host "branch=$branch"
    Write-Host "repo=$repo"
    Write-Host "appName=$appName"
    Write-Host "gitProviderUrl=$gitProviderUrl"
    Write-Host "extRepo=$extRepo"
    Write-Host "extFork=$extFork"
    Write-Host "extBranch=$extBranch"
    Write-Host "npmTarget=$npmTarget"
    Write-Host "extTests=$extTests"
    Write-Host "podmanPath=$podmanPath"
    Write-Host "initialize=$initialize"
    Write-Host "start=$start"
    Write-Host "rootful=$rootful"
    Write-Host "userNetworking=$userNetworking"
    Write-Host "envVars=$envVars"
    Write-Host "podmanProvider=$podmanProvider"
    Write-Host "secretFile=$secretFile"
    Write-Host "scriptPaths=$scriptPaths"
    Write-Host "saveTraces=$saveTraces"
    Write-Host "runAsAdmin=$runAsAdmin"
    Write-Host "podmanDownloadUrl=$podmanDownloadUrl"
    Write-Host "installWSL=$installWSL"
    Write-Host "debugScript=$debugScript"
    Write-Host "nodeVersion=$nodeVersion"
    Write-Host "pnpmVersion=$pnpmVersion"
}

# Execution beginning
Write-Host "E2E runner script is being run for $appName (repo: $repo)..."
$actualUser=whoami
Write-Host "Whoami: $actualUser"

write-host "Switching to a target folder: " $targetFolder
cd $targetFolder
write-host "Create a $resultsFolder in targetFolder"
mkdir -p $resultsFolder
$workingDir=Get-Location
write-host "Working location: " $workingDir
$targetLocation="$workingDir\$resultsFolder"

# Capture resources path location
$resourcesPath=$workingDir

# Location for arbitrary scripts
$scriptsPath = Join-Path $workingDir 'scripts'

# define targetLocationTmpScp for temporary script files and outputs
$targetLocationTmpScp="$targetLocation\scripts"
New-Item -ErrorAction Ignore -ItemType directory -Path $targetLocationTmpScp

# Specify the user profile directory
$userProfile = $env:USERPROFILE

# Output file for built podman desktop binary
$outputFile = "podman-location.log"

# Specify the shared tools directory
$toolsInstallDir = Join-Path $userProfile 'tools'
if (-not(Test-Path -Path $toolsInstallDir)) {
    write-host "Tools directory does not exists, creating..."
    mkdir -p $toolsInstallDir
}

# Installation of application
$podmanDesktopBinary=""

if ([string]::IsNullOrWhiteSpace($pdPath))
{
    if (-not [string]::IsNullOrWhiteSpace($pdUrl)) {
        # set binary path
        if ($pdUrl.Contains('setup')) {
            try {
                Download-App('pd-setup.exe')
            } catch {
                Cleanup-Environment
                throw
            }
            write-host "Installing $appName from setup.exe file..."
            Start-Process -Wait -FilePath "$workingDir\pd-setup.exe" -ArgumentList "/S" -PassThru
            $localAppDataPrograms="$env:LOCALAPPDATA\Programs"
            Get-ChildItem -Path $localAppDataPrograms
            $pdLocalAppData="$localAppDataPrograms\$appNameSlug"
            if (Test-Path -Path "$pdLocalAppData") {
                write-host "$appName installation path: $pdLocalAppData"
            } else {
                $pdLocalAppData="$localAppDataPrograms\$appName"
                if (Test-Path -Path "$pdLocalAppData") {
                    write-host "$appName installation path: $pdLocalAppData"
                } else {
                    write-host "$appName installation path is missing..."
                    Cleanup-Environment
                    exit 1
                }
            }
            $pdPath="$pdLocalAppData\$appName.exe"
            write-host "$appName is installed on expected path: $pdLocalAppData"
            if (Test-Path -Path $pdPath -PathType Leaf) {
                write-host "$appName installation present..."
                mv "$pdPath" "$pdLocalAppData\pd.exe"
                write-host
                $podmanDesktopBinary="$pdLocalAppData\pd.exe"
            } else {
                write-host "$appName binary is missing..."
                ls $pdLocalAppData
                Cleanup-Environment
                exit 1
            }
        } else {
            try {
                Download-App('pd.exe')
            } catch {
                Cleanup-Environment
                throw
            }
            write-host "Only a binary is available from url..."
            $podmanDesktopBinary="$workingDir\pd.exe"
        }
    }
} else {
    # set application binary path
    $podmanDesktopBinary=$pdPath
}

# load variables
Load-Variables

# load secrets
Load-Secrets

# Install VC Redistributable
write-host "Install VC_Redistributable"
if (-not (Test-Path -Path "$toolsInstallDir\vc_redist.x64.exe" -PathType Container)) {
    Invoke-WebRequest -Uri "https://aka.ms/vs/17/release/vc_redist.x64.exe" -OutFile "$toolsInstallDir\vc_redist.x64.exe"
    $vcredistInstaller = "$toolsInstallDir\vc_redist.x64.exe"

    if (Test-Path $vcredistInstaller) {
        Start-Process -FilePath $vcredistInstaller -ArgumentList "/install", "/passive", "/norestart" -Wait
    } else {
        Write-Host "Installer not found at $vcredistInstaller"
    }
}

# Install or put the tool on the path, path is regenerated 
# TODO: this is not ideal for bare metal machines, as it always add new entry into PATH
# for ephemeral machines this is ok.
# TODO: add check for node version as it might break the install/compile commands
if (-not (Command-Exists "node -v")) {
    # Download and install the latest version of Node.js
    write-host "Installing node"
    # $nodeVersion = (Invoke-RestMethod -Uri 'https://nodejs.org/dist/index.json' | Sort-Object -Property version -Descending)[0].version
    if (-not (Test-Path -Path "$toolsInstallDir\node-$nodeVersion-win-x64" -PathType Container)) {
        Invoke-WebRequest -Uri "https://nodejs.org/dist/$nodeVersion/node-$nodeVersion-win-x64.zip" -OutFile "$toolsInstallDir\nodejs.zip"
        Expand-Archive -Path "$toolsInstallDir\nodejs.zip" -DestinationPath $toolsInstallDir
    }
    # we need to set node for local access in actually running script
    $nodePath = "$toolsInstallDir\node-$nodeVersion-win-x64\"
    $env:Path += ";$nodePath"
    # Setting node to be available for the machine scope
    # requires admin access
    if (-not (Is-In-Path $nodePath 'MACHINE' )) {
        $command="[Environment]::SetEnvironmentVariable('Path', (`$Env:Path + ';$nodePath'), 'MACHINE')"
        Start-Process powershell.exe -ArgumentList "-NoProfile", "-ExecutionPolicy Bypass", "-Command $command" -Verb RunAs -Wait
        write-host "$([Environment]::GetEnvironmentVariable('Path', 'MACHINE'))"
    }
}
# verify node, npm, pnpm installation
node -v
npm -v

# Install pnpm
write-host "Installing pnpm"
npm install -g pnpm@$pnpmVersion
pnpm --version

# GIT clone and checkout part
if (-not (Command-Exists "git version")) {
    # Download and install Git
    write-host "Installing git"
    if (-not (Test-Path -Path "$toolsInstallDir\git" -PathType Container)) {
        Invoke-WebRequest -Uri "https://github.com/git-for-windows/git/releases/download/v2.42.0.windows.2/MinGit-$gitVersion-64-bit.zip" -OutFile "$toolsInstallDir\git.zip"
        Expand-Archive -Path "$toolsInstallDir\git.zip" -DestinationPath "$toolsInstallDir\git"
    }
    $env:Path += ";$toolsInstallDir\git\cmd"
}

# Install WSL if requested
if ($installWSL -eq "1") {
    Write-Host "Checking WSL installation..."
    wsl -l -v
    $installed = $?
    if (!$installed) {
        Write-Host "Installing WSL2..."
        wsl --set-default-version 2
        wsl --install --no-distribution
        $distroMissing = $?
        if ($distroMissing) {
            Write-Host "WSL enabled, but distro is missing. Installing default distro..."
            wsl --install --no-launch
        }
    }
}

if (-not (Command-Exists "podman")) {
    write-host "Podman is not installed, installing..."
    # Download and install the (nightly) podman for windows
    if (-not [string]::IsNullOrWhiteSpace($podmanDownloadUrl)) {

        # Installation of the zip podman achive
        $extension = [IO.Path]::GetExtension($podmanDownloadUrl)
        $podmanProgramFiles="$env:ProgramFiles\RedHat\Podman\"
        $podmanPath=""
        $useUserScope=$false  # Track whether to use User or Machine scope for PATH
        # Only treat the GitHub API artifact archive endpoint as an Actions
        # artifact (not a URL that merely contains that path substring).
        $isActionsArtifact = $podmanDownloadUrl -match '^https://api\.github\.com/repos/[^/]+/[^/]+/actions/artifacts/\d+/zip(\?.*)?$'

        if ($isActionsArtifact) {
            if ([string]::IsNullOrWhiteSpace($env:GITHUB_TOKEN)) {
                Throw "GITHUB_TOKEN is required to download GitHub Actions artifact archives"
            }
            write-host "Downloading Podman Actions artifact archive from $podmanDownloadUrl"
            $zipPath = "$toolsInstallDir\podman-artifact.zip"
            $extractDir = "$toolsInstallDir\podman-artifact"
            # Drop any leftover archive so a failed download cannot leave a
            # previous build for Expand-Archive to install.
            if (Test-Path $zipPath) {
                Remove-Item -Force $zipPath
            }
            Download-File -Uri $podmanDownloadUrl -OutFile $zipPath
            if (Test-Path $extractDir) {
                Remove-Item -Recurse -Force $extractDir
            }
            New-Item -ItemType Directory -Force -Path $extractDir | Out-Null
            Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force
            $msiFound = Get-ChildItem -Path $extractDir -Recurse -Filter '*.msi' | Select-Object -First 1
            if (-not $msiFound) {
                Get-ChildItem -Path $extractDir -Recurse | ForEach-Object { write-host $_.FullName }
                Throw "No MSI file found inside Actions artifact archive"
            }
            $msiPath = "$toolsInstallDir\podman.msi"
            Copy-Item -Force $msiFound.FullName $msiPath
            write-host "Installing Podman MSI silently from Actions artifact..."
            $msiLogFile = "$targetLocation\podman-msi.log"
            # Quote paths: Start-Process joins ArgumentList without quoting.
            $msiArgs = @("/package", "`"$msiPath`"", "/quiet", "/l*v", "`"$msiLogFile`"")
            $process = Start-Process msiexec.exe -ArgumentList $msiArgs -PassThru -Wait
            write-host "Install process exit code: " $process.ExitCode
            if ($process.ExitCode -ne 0) {
                if (Test-Path $msiLogFile) {
                    write-host "MSI Installation Log:"
                    Get-Content $msiLogFile | ForEach-Object { write-host $_ }
                }
                Throw "Podman MSI installation failed with exit code: $($process.ExitCode). Check log above for details."
            }
            $podmanPath="$env:LOCALAPPDATA\Programs\Podman\"
            $useUserScope=$true  # MSI installs to user directory (no admin required)
        } elseif ($extension -eq '.zip') {
            $podmanFolder="podman-remote-release-windows_amd64"
            write-host "Downloading podman archive from $podmanDownloadUrl"
            if (-not (Test-Path -Path "$toolsInstallDir\podman" -PathType Container)) {
                Download-File -Uri $podmanDownloadUrl -OutFile "$toolsInstallDir\podman.zip"
                mkdir -p "$toolsInstallDir\podman"
                Expand-Archive -Path "$toolsInstallDir\podman.zip" -DestinationPath "$toolsInstallDir\podman" -Force
            }
            # we need to find out the folder name extracted from archive, could be podman-5.1.0 or podman-5.2.0-dev
            $podmanFolderName=ls "$toolsInstallDir\podman" -Name
            write-host "Extracted Podman Installation folder found: $podmanFolderName"
            $podmanPath="$toolsInstallDir\podman\$podmanFolderName\usr\bin"
            $useUserScope=$true  # ZIP installs to user directory
            # To use gvproxy from achived installation, Path solution does not exist
            # See , set the helper_binaries_dir key in the `[engine]` section of containers.conf
            # We need to either use podman_helper_dir or place binaries at "C:\Program Files\RedHat\Podman\"
            # For now only for hyperv
            if (-not [string]::IsNullOrWhiteSpace($podmanProvider) -and $podmanProvider -eq "hyperv") {
                if (-not (Test-Path -Path $podmanProgramFiles)) {
                    write-host "Copying podman binary helper files into program files..."
                    $command="New-Item -ItemType Directory -Path '$podmanProgramFiles'"
                    #Start-Process powershell.exe -ArgumentList "-NoProfile", "-ExecutionPolicy Bypass", "-Command $command" -Verb RunAs -Wait
                    Invoke-Admin-Command -Command $command -WorkingDirectory $(pwd) -Privileged "1" -TargetFolder $targetLocationTmpScp
                    $commandCopy="Copy-Item -Path '$podmanPath\*' -Destination '$podmanProgramFiles'"
                    #Start-Process powershell.exe -ArgumentList "-NoProfile", "-ExecutionPolicy Bypass", "-Command $commandCopy" -Verb RunAs -Wait
                    Invoke-Admin-Command -Command $commandCopy -WorkingDirectory $(pwd) -Privileged "1" -TargetFolder $targetLocationTmpScp
                }
            }
        } elseif ($extension -eq '.exe') {
            write-host "Downloading podman setup.exe from $podmanDownloadUrl"
            Download-File -Uri $podmanDownloadUrl -OutFile "$toolsInstallDir\podman.exe"
            # Install the setup.exe
            write-host "Install Podman from setup.exe silently.."
            $process = Start-Process -FilePath "$toolsInstallDir\podman.exe" -ArgumentList "/S" -PassThru -Wait
            write-host "Install process exit code: " $process.ExitCode
            if ($process.ExitCode -eq 1618) {
                write-host "Re-trying Podman installation later, another installation is in progress"
                Start-Sleep -Seconds 60
                $process = Start-Process -FilePath "$toolsInstallDir\podman.exe" -ArgumentList "/S" -PassThru -Wait
                write-host "Second install process exit code: " $process.ExitCode
            }
            # It seems that we need to put installed podman path on the system PATH in order for podman to be accessible in the session
            $podmanPath=$podmanProgramFiles
            $useUserScope=$false  # EXE installs to Program Files (system-wide)
        } elseif ($extension -eq '.msi') {
            write-host "Downloading podman MSI installer from $podmanDownloadUrl"
            Download-File -Uri $podmanDownloadUrl -OutFile "$toolsInstallDir\podman.msi"
            # Install MSI using user-scope installation (default, no admin required)
            write-host "Installing Podman MSI silently..."
            $msiLogFile = "$targetLocation\podman-msi.log"
            # Quote paths: Start-Process joins ArgumentList without quoting.
            $msiArgs = @("/package", "`"$toolsInstallDir\podman.msi`"", "/quiet", "/l*v", "`"$msiLogFile`"")
            $process = Start-Process msiexec.exe -ArgumentList $msiArgs -PassThru -Wait
            write-host "Install process exit code: " $process.ExitCode
            if ($process.ExitCode -ne 0) {
                if (Test-Path $msiLogFile) {
                    write-host "MSI Installation Log:"
                    Get-Content $msiLogFile | ForEach-Object { write-host $_ }
                }
                Throw "Podman MSI installation failed with exit code: $($process.ExitCode). Check log above for details."
            }
            # MSI user-scope installation path
            $podmanPath="$env:LOCALAPPDATA\Programs\Podman\"
            $useUserScope=$true  # MSI installs to user directory (no admin required)
        }

        if (Test-Path -Path $podmanPath) {
            # Add to current session PATH unless it is there already
            $env:Path += ";$podmanPath"
            
            # Set PATH persistently based on installation type
            if ($useUserScope) {
                # User-scope installation (ZIP, MSI) - no admin required
                write-host "Adding Podman location: $podmanPath, on the User PATH"
                write-host "Setting $podmanPath on PATH with User scope"
                $currentUserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
                if (-not $currentUserPath.Contains($podmanPath)) {
                    [Environment]::SetEnvironmentVariable('Path', ($currentUserPath + ';' + $podmanPath), 'User')
                }
                write-host "User PATH updated: $([Environment]::GetEnvironmentVariable('Path', 'User'))"
            } else {
                # System-wide installation (EXE) - requires admin
                write-host "Adding Podman location: $podmanPath, on the System PATH"
                write-host "Setting $podmanPath on PATH with Machine scope"
                $command="[Environment]::SetEnvironmentVariable('Path', (`$Env:Path + ';$podmanPath'), 'MACHINE')"
                Start-Process powershell.exe -ArgumentList "-NoProfile", "-ExecutionPolicy Bypass", "-Command $command" -Verb RunAs -Wait
                write-host "$([Environment]::GetEnvironmentVariable('Path', 'MACHINE'))"
            }

            # store the podman installation
            cd "$workingDir\$resultsFolder"
            write-host "Podman installation path will be stored in $outputFile"
            "'$podmanPath'" | Out-File -FilePath $outputFile -NoNewline
            podman -v
        } else {
            Write-Host "The path $podmanPath does not exist, verify downloadUrl and version"
            Throw "Expected Podman Path: $podmanPath does not exist"
        }
    } else {
        Write-Host "Podman not found and no download URL provided"
    }
} else {
    write-host "Podman is already installed on the system"
    podman -v
}

# If the provider is hyperv, we need to allow podman in defender's firewall
if (-not [string]::IsNullOrWhiteSpace($podmanProvider) -and $podmanProvider -eq "hyperv") {
    write-host "Enable podman (with hyperv) to send and receive requests through the firewall"
    $commandPath=$(get-command podman).Path
    $inbound="New-NetFirewallRule -DisplayName 'podman' -Direction Inbound -Program $commandPath -Action Allow -Profile Private"
    $outbound="New-NetFirewallRule -DisplayName 'podman' -Direction Outbound -Program $commandPath -Action Allow -Profile Private"
    Start-Process powershell -verb runas -ArgumentList $inbound -wait
    Start-Process powershell -verb runas -ArgumentList $outbound -wait
}

# Setup podman machine in the host system
if ($initialize -eq "1") {
    $thisDir=$(pwd)
    $flags = ""
    if ($rootful -eq "1") {
        $flags += "--rootful "
    }
    if ($userNetworking -eq "1") {
        $flags += "--user-mode-networking "
    }
    $flags = $flags.Trim()
    $flagsArray = $flags -split ' '
    write-host "Initializing podman machine, command: podman machine init $flags"
    $logFile = "$workingDir\$resultsFolder\podman-machine-init.log"
    "podman machine init $flags" > $logFile
    if($flags) {
        # If more flag will be necessary, we have to consider composing the command other way
        # ie. https://stackoverflow.com/questions/6604089/dynamically-generate-command-line-command-then-invoke-using-powershell
        if (-not [string]::IsNullOrWhiteSpace($podmanProvider) -and $podmanProvider -eq "hyperv") {
            Write-Host "Initialize HyperV podman machine with flags ..."
            Invoke-Admin-Command -Command "podman machine init $flags" -WorkingDirectory $thisDir -EnvVarName "CONTAINERS_MACHINE_PROVIDER" -EnvVarValue "hyperv" -Privileged "1" -TargetFolder $targetLocationTmpScp
        } else {
            podman machine init $flagsArray >> $logFile
        }
    } else {
        if (-not [string]::IsNullOrWhiteSpace($podmanProvider) -and $podmanProvider -eq "hyperv") {
            Write-Host "Initialize HyperV podman machine ..."
            Invoke-Admin-Command -Command "podman machine init" -WorkingDirectory $thisDir -EnvVarName "CONTAINERS_MACHINE_PROVIDER" -EnvVarValue "hyperv" -Privileged "1" -TargetFolder $targetLocationTmpScp
        } else {
            podman machine init >> $logFile
        }
    }
    if ($start -eq "1") {
        if (-not [string]::IsNullOrWhiteSpace($podmanProvider) -and $podmanProvider -eq "hyperv") {
            Write-Host "Starting HyperV Podman Machine ..."
            Invoke-Admin-Command -Command "podman machine start" -WorkingDirectory $thisDir -EnvVarName "CONTAINERS_MACHINE_PROVIDER" -EnvVarValue "hyperv" -Privileged "1" -TargetFolder $targetLocationTmpScp -WaitForCommand $false
        } else {
            write-host "Starting podman machine..."
            "podman machine start" >> $logFile
            podman machine start >> $logFile
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($podmanProvider) -and $podmanProvider -eq "hyperv") {
        Write-Host "List HyperV Podman Machine ..."
        Invoke-Admin-Command -Command "podman machine ls" -WorkingDirectory $thisDir -EnvVarName "CONTAINERS_MACHINE_PROVIDER" -EnvVarValue "hyperv" -Privileged "1" -TargetFolder $targetLocationTmpScp
    } else {
        podman machine ls >> $logFile
    }

    ## Podman Machine smoke tests
    # the tests expect podman machine to be up
    if ($smokeTests -eq "1") {
        $testsLogFile = "$workingDir\$resultsFolder\podman-machine-tests.log"
        # TODO: include basic tests for podman machine verification 
    }
}


# checkout repository
# Clean up secrets and re-throw when a checkout fails, so the run stops with
# the original error instead of cascading into confusing pnpm errors
try {
    Clone-Checkout $repo $fork $branch $gitProviderUrl

    if ($extTests -eq "1") {
        Clone-Checkout $extRepo $extFork $extBranch $gitProviderUrl
    }
} catch {
    Cleanup-Environment
    throw
}

# pnpm INSTALL AND TEST PART
# The directory checkout must be kept here so that Execute-scripts can find the scripts on expected path
# Also required for running scripts with hyperv in individual process
$thisDir="$workingDir\$repo"
cd $thisDir

# Expose the target folder to the executed scripts (it is only a runner.ps1
# parameter otherwise, not an environment variable on the Windows host).
$env:TARGET_FOLDER = $workingDir

# Execute the arbitrary code from external source
Execute-Scripts

# Safeguard that directory did not change
write-host "Actual directory $(pwd)"

write-host "Installing dependencies of $repo"
pnpm install --frozen-lockfile 2>&1 | Tee-Object -FilePath 'output.log' -Append

# Running the e2e tests
if ($extTests -ne "1") {
    write-host "Running the e2e playwright tests using target: $npmTarget, binary used: $podmanDesktopBinary"
    if (-not [string]::IsNullOrWhiteSpace($podmanProvider) -and $podmanProvider -eq "hyperv") {
        Write-Host "Running tests with hyperv with admin privileges"
        Invoke-Admin-Command -Command "pnpm $npmTarget" -WorkingDirectory $thisDir -EnvVarName "CONTAINERS_MACHINE_PROVIDER" -EnvVarValue "hyperv" -Privileged "1" -TargetFolder $targetLocationTmpScp -WaitForCommand $false -WaitTimeout 7200 -SetSecrets "1"
    } elseif ($runAsAdmin -eq "1") {
        Write-Host "Running tests with admin privileges"
        Invoke-Admin-Command -Command "pnpm $npmTarget" -WorkingDirectory $thisDir -Privileged "1" -TargetFolder $targetLocationTmpScp -WaitForCommand $false -WaitTimeout 7200 -SetSecrets "1"
    } else {
        pnpm $npmTarget 2>&1 | Tee-Object -FilePath 'output.log' -Append
    }
    ## Collect results
    Collect-Logs $repo
} else {
    write-host "Building $repo to run e2e from extension repo"
    pnpm test:e2e:build 2>&1 | Tee-Object -FilePath 'output.log' -Append
}

## run extension e2e tests
if ($extTests -eq "1") {
    $thisDir="$workingDir\$extRepo"
    cd $thisDir
    write-host "Add latest version of the @podman-desktop/tests-playwright into right package.json"
    if (Test-Path "$workingDir\$extRepo\tests\playwright") {
        cd tests/playwright
    }
    pnpm add -D @podman-desktop/tests-playwright@next
    cd "$workingDir\$extRepo"
    write-host "Installing dependencies of $extRepo"
    pnpm install --frozen-lockfile 2>&1 | Tee-Object -FilePath 'output.log' -Append
    write-host "Running the e2e playwright tests using target: $npmTarget"
    if (-not [string]::IsNullOrWhiteSpace($podmanProvider) -and $podmanProvider -eq "hyperv") {
        Write-Host "Running tests with hyperv with admin privileges"
        Invoke-Admin-Command -Command "pnpm $npmTarget" -WorkingDirectory $thisDir -EnvVarName "CONTAINERS_MACHINE_PROVIDER" -EnvVarValue "hyperv" -Privileged "1" -TargetFolder $targetLocationTmpScp -WaitForCommand $false -WaitTimeout 7200 -SetSecrets "1"
    } elseif ($runAsAdmin -eq "1") {
        Write-Host "Running tests with admin privileges"
        Invoke-Admin-Command -Command "pnpm $npmTarget" -WorkingDirectory $thisDir -Privileged "1" -TargetFolder $targetLocationTmpScp -WaitForCommand $false -WaitTimeout 7200 -SetSecrets "1"
    } else {
        pnpm $npmTarget 2>&1 | Tee-Object -FilePath 'output.log' -Append
    }
    ## Collect results
    Collect-Logs $extRepo
}

# Cleaning up (secrets, env. vars.)
Cleanup-Environment

# Cleaning up executables (best effort, must never fail the run)
$exeNames = @("docker-compose", "kubectl", "kind", "minikube", "crc")
Write-Host "Clean up executables: $exeNames"
foreach ($executable in $exeNames) {
    # Only match applications, so an alias or function (e.g. curl in Windows PowerShell 5.1) is never picked up
    $cmd = Get-Command $executable -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmd) {
        Write-Host "$executable not found, nothing to remove."
        continue
    }
    $exePath = $cmd.Source
    Write-Host "Removing $executable from $exePath"
    try {
        Remove-Item -LiteralPath $exePath -Force -ErrorAction Stop
    } catch {
        # Handled on purpose: a failure here (e.g. crc.exe installed by an MSI under
        # Program Files, which the non-admin user cannot delete) must not write to the
        # error stream, as that would make the whole script exit non-zero and trigger
        # a full re-run of the suite in the runner image.
        Write-Warning "Could not remove $executable at ${exePath}: $($_.Exception.Message)"
    }
}

write-host "Script finished..."
