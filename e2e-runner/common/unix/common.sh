#!/bin/bash
# Common bash utility functions for e2e-runner macOS/RHEL scripts

# Detect file type and return MIME type
detect_file_type() {
    local file_path="$1"
    file -b --mime-type "$file_path"
}

# Download a file with optional GitHub authentication.
# Uses GITHUB_TOKEN from the environment (secret-file → load_secrets, or
# caller-exported). Only attaches the token for https://github.com/ and
# https://api.github.com/ URLs. curl -L does not forward Authorization across
# host redirects by default.
download_file() {
    local url="$1"
    local outfile="$2"
    if [ -n "${GITHUB_TOKEN:-}" ] && echo "$url" | grep -Eq '^https://(api\.)?github\.com/'; then
        curl -fsSL -o "$outfile" \
            -H "Authorization: Bearer ${GITHUB_TOKEN}" \
            -H "Accept: application/vnd.github+json" \
            -H "X-GitHub-Api-Version: 2022-11-28" \
            "$url" || {
            echo "Error: failed to download from $url (HTTP error)"
            exit 1
        }
    else
        curl -fsSL -o "$outfile" "$url" || {
            echo "Error: failed to download from $url (HTTP error)"
            exit 1
        }
    fi
}

# Add path to PATH environment variable if not already present
add_to_path() {
    local new_path="$1"
    if [[ ":$PATH:" != *":$new_path:"* ]]; then
        export PATH="$new_path:$PATH"
        echo "Added $new_path to PATH"
    else
        echo "$new_path already in PATH"
    fi
}

# Create directory if it doesn't exist
ensure_directory() {
    local dir_path="$1"
    if [ ! -d "$dir_path" ]; then
        echo "Creating directory: $dir_path"
        mkdir -p "$dir_path"
    fi
}

# Load environment variables from comma-separated string
load_variables() {
    echo "Loading Variables passed into image"
    echo "Env. Vars String: '$envVars'"
    # Check if the input string is not null or empty
    if [ -n "$envVars" ]; then
        # use input field separator
        IFS=',' read -ra VARIABLES <<< "$envVars"

        for variable in "${VARIABLES[@]}"; do
            echo "Processing $variable"
            # Split each variable definition
            IFS='=' read -r name value <<< "$variable"

            # Check if the variable assignment is in VAR=Value format
            if [ -n "$value" ]; then
                # Set the environment variable
                export "$name"="$value"
                newValue="${!name}"
                script_env_vars+=("$name")
            else
                echo "Invalid variable assignment: $variable"
            fi
        done
    else
        echo "Input string is empty."
    fi
    # check if we have explicit podman provider env. var. added
    # Darwin only for now
    if [ -n "$podmanProvider" ]; then
        echo "Settings CONTAINERS_MACHINE_PROVIDER: $podmanProvider"
        export CONTAINERS_MACHINE_PROVIDER=$podmanProvider
        script_env_vars+=("CONTAINERS_MACHINE_PROVIDER")
    fi
}

# Execute custom scripts from comma-separated paths
execute_scripts() {
    echo "Loading Paths passed into image"
    echo "ScriptPaths String: '$scriptPaths'"

    # Check if the input string is not null or empty
    if [[ -n "$scriptPaths" ]]; then
        scripts_folder="$resourcesPath/unix/scripts"

        # Split the input using comma separator
        IFS=',' read -r -a paths <<< "$scriptPaths"

        for path in "${paths[@]}"; do
            path=$(echo "$path" | xargs) # Trim whitespace
            echo "Processing $path"
            script_path="$scripts_folder/$path"

            if [[ -f "$script_path" ]]; then
                echo "Executing $script_path"
                bash "$script_path"
            else
                echo "$script_path does not exist"
            fi
        done
    fi
}

# Load secrets from file into environment variables
# Sensitive keys (*_API_KEY, *_SECRET, *_TOKEN, *_PASSWORD) are deferred to avoid leaking during build.
# Call restore_deferred_secrets() before test execution.
declare -a deferred_secret_names
DEFERRED_SECRETS_FILE=""

load_secrets() {
    if [ -n "$secretFile" ]; then
        secretFilePath="$resourcesPath/$secretFile"
        if [ -f "$secretFilePath" ]; then
            echo "Loading Secrets from file: $secretFilePath"
            DEFERRED_SECRETS_FILE=$(mktemp "$HOME/.e2e-deferred-secrets.XXXXXX") || {
                echo "Error: Cannot create deferred secrets file in $HOME"
                exit 1
            }
            chmod 600 "$DEFERRED_SECRETS_FILE"
            # No trap here: the runners register their own EXIT handler, which
            # calls cleanup_environment (and so removes this file), and setting
            # one here would replace it.
            while IFS='=' read -r key value || [ -n "$key" ]; do
                # Ignore comments and empty lines
                if [[ ! $key =~ ^[[:space:]]*# && $key =~ [^[:space:]] ]]; then
                    # Trim leading and trailing whitespaces
                    key=$(echo "$key" | sed 's/^[ \t]*//;s/[ \t]*$//')
                    value=$(echo "$value" | sed 's/^[ \t]*//;s/[ \t]*$//')
                    # Defer sensitive keys to prevent leaking during build
                    # GITHUB_TOKEN is needed at build time to avoid API rate limits
                    if [[ "$key" =~ _(API_KEY|SECRET|TOKEN|PASSWORD)$ && "$key" != "GITHUB_TOKEN" ]]; then
                        echo "$key=$value" >> "$DEFERRED_SECRETS_FILE"
                        deferred_secret_names+=("$key")
                        echo "Deferred secret: $key"
                    else
                        export "$key"="$value"
                        script_env_vars+=("$key")
                    fi
                fi
            done < "$secretFilePath"
            echo "Secrets loaded. ${#deferred_secret_names[@]} deferred until test execution."
        else
            echo "Secret File path $secretFilePath does not exist"
        fi
    else
        echo "Secret file Parameter not set"
    fi
}

# Restore deferred secrets into the environment right before test execution
restore_deferred_secrets() {
    if [ -f "$DEFERRED_SECRETS_FILE" ]; then
        local count=0
        while IFS='=' read -r key value || [ -n "$key" ]; do
            if [ -n "$key" ]; then
                export "$key"="$value"
                script_env_vars+=("$key")
                count=$((count + 1))
            fi
        done < "$DEFERRED_SECRETS_FILE"
        echo "Restored $count deferred secret(s) for test execution"
    elif [ ${#deferred_secret_names[@]} -gt 0 ]; then
        echo "Error: ${#deferred_secret_names[@]} secrets were deferred but $DEFERRED_SECRETS_FILE is missing"
        exit 1
    fi
}

# Remove deferred secrets from environment and delete the file
cleanup_deferred_secrets() {
    for name in "${deferred_secret_names[@]}"; do
        unset "$name" 2>/dev/null
    done
    rm -f "$DEFERRED_SECRETS_FILE"
}

# Remove the secrets file and unset runner-set environment variables.
# Registered on EXIT so early failures do not leave secrets behind.
cleanup_environment() {
    if [ -n "${secretFile:-}" ] && [ -n "${resourcesPath:-}" ] && [ -f "${resourcesPath:-}/$secretFile" ]; then
        echo "Removing secrets file: ${resourcesPath:-}/$secretFile"
        rm -f "${resourcesPath:-}/$secretFile"
    fi
    if [ "${#script_env_vars[@]}" -gt 0 ]; then
        unset "${script_env_vars[@]}" 2>/dev/null || true
    fi
    cleanup_deferred_secrets
}

# Clone repository and checkout the given ref (branch, tag or commit SHA).
# The checkout is shallow (depth 1), like actions/checkout, to avoid
# pulling the full history of repositories that are several GB in size.
clone_checkout() {
    local_repo=$1
    local_fork=$2
    local_branch=$3
    local_git_provider_url="${4:-https://github.com}"
    # Guard against an empty or path-like repository name: an empty name
    # would otherwise resolve to the whole working directory and delete it.
    case "$local_repo" in
        ""|.|..|*/*) echo "ERROR: invalid repository name '$local_repo'"; exit 1 ;;
    esac
    # An empty branch means the remote default branch
    if [ -z "$local_branch" ]; then
        echo "No branch specified, using the remote default branch"
        local_ref="HEAD"
    else
        local_ref="$local_branch"
    fi
    repositoryURL="$local_git_provider_url/$local_fork/$local_repo.git"
    repo_path="$workingDir/$local_repo"
    echo "Working Dir: $workingDir"
    cd "$workingDir" || exit 1
    echo "Cloning $local_repo"
    # Reuse the folder only when it is a usable checkout of the expected
    # remote (e.g. one left behind by the builder); anything else, such as
    # the leftovers of an aborted run, is removed so the clone starts clean.
    if [ -d "$repo_path" ]; then
        if [ -d "$repo_path/.git" ] \
           && git -C "$repo_path" rev-parse -q --verify HEAD >/dev/null 2>&1 \
           && [ "$(git -C "$repo_path" remote get-url origin 2>/dev/null)" = "$repositoryURL" ]; then
            echo "Reusing existing checkout of $repositoryURL"
        else
            echo "$repo_path is not a valid checkout of $repositoryURL, removing it"
            rm -rf "$repo_path" || { echo "ERROR: failed to remove $repo_path"; exit 1; }
        fi
    fi
    if [ ! -d "$repo_path" ]; then
        echo "Initializing $repo_path for $repositoryURL"
        { git init -q "$repo_path" && git -C "$repo_path" remote add origin "$repositoryURL"; } \
            || { echo "ERROR: failed to initialize $repo_path"; exit 1; }
    fi

    cd "$repo_path" || exit 1
    echo "Fetching $local_ref from $repositoryURL (depth 1)"
    if ! git -c protocol.version=2 fetch --depth 1 --no-tags origin "$local_ref"; then
        echo "ERROR: failed to fetch '$local_ref' from $repositoryURL"
        # A shallow fetch only accepts full commit SHAs; abbreviated ones
        # fail with a generic 'couldn't find remote ref', so add a hint.
        if [[ "$local_ref" =~ ^[0-9a-fA-F]{7,39}$ ]]; then
            echo "HINT: '$local_ref' looks like an abbreviated SHA; abbreviated SHAs are not supported by a shallow fetch, pass the full 40-character SHA"
        fi
        exit 1
    fi
    # --force discards local edits to tracked files, e.g. the package.json
    # change made by extension runs; untracked files such as node_modules
    # are kept.
    git checkout --force --detach FETCH_HEAD \
        || { echo "ERROR: failed to check out '$local_ref' in $local_repo"; exit 1; }
    echo "Checked out $local_ref at $(git log -1 --format='%H (%s)')"
}

# Copy files if source exists
copy_exists() {
    local source=$1
    local target=$2
    if [ -e $source ]; then
        echo "Copying files from $source to $target"
        cp -r $source $target
    else
        echo "Path $source does not exist"
    fi
}

# Collect test logs and results
collect_logs() {
    local folder="$1"
    mkdir -p "$workingDir/$resultsFolder/$folder"
    local source="$workingDir/$folder"
    local target="$workingDir/$resultsFolder/$folder"
    echo "Collecting the results from: $source, to: " $target

    local junits=()
    while IFS= read -r file; do
        # Only add to array if the file string is not empty
        [ -n "$file" ] && junits+=("$file")
    done < <(find "$source" -type f -name "junit*.xml" 2>/dev/null)

    local count=${#junits[@]}

    if [ "$count" -eq 0 ]; then
        echo "WARNING: No JUnit file found anywhere in $source"
    else
        if [ "$count" -gt 1 ]; then
            echo "WARNING: Expected exactly one JUnit file, but found $count! Proceeding with the first one."
        fi

        local junit="${junits[0]}"
        local target_path="$workingDir/$resultsFolder/junit-$folder-results.xml"

        echo "Found Junit file: $junit"
        echo "Copying $junit to $target_path"
        if cp "$junit" "$target_path"; then
            echo "Remove the original junit file to avoid duplicates"
            rm "$junit"
        fi
    fi

    if (( extTests == 1 )); then
        echo "Removing possible models from working directories"
        ls $source/**/output/**/*.gguf
        rm -rf $source/**/output/**/*.gguf
        echo "Removing possible VM files from **/images/*"
        ls $source/**/output/**/images/
        rm -rf $source/**/output/**/images/*
    fi

    ls $source/**/output/**/plugins/*
    rm -rf $source/**/output/**/plugins/*

    copy_exists "$source/output.log" $target
    copy_exists "$source/tests/output/" $target
    copy_exists "$source/tests/playwright/output/" $target
    copy_exists "$source/tests/playwright/tests/output/" $target
    # reduce the size of the artifacts
    # remove resources
    echo "Removing resources artifacts"
    rm -rf $target/resources
    rm -rf $target/*/resources
    rm -rf $target/**/resources
    echo "Removing plugins from pd home dir - contains node_modules"
    rm -rf $target/**/plugins/*
    # remove raw traces
    if [ -d "$target/traces" ]; then
        echo "Removing raw playwright trace files: ./**/traces/raw"
        rm -r "$target/traces/raw"
        if (( saveTraces == 0)); then
            echo "Removing all traces from test artifacts, mainly due capacity reasons"
            rm -rf "$target/traces"
        fi
    fi
}
