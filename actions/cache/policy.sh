#!/usr/bin/env bash
set -euo pipefail

skip() { echo "CIPool cache skipped: $1"; exit 0; }

[[ $RUNNER_KIND == self-hosted && $RUNNER_OS == Linux && $PRIVATE_REPO == true &&
   $GITHUB_REF == refs/heads/* && $GITHUB_REF != refs/heads/dependabot/* &&
   $GITHUB_ACTOR != *'[bot]' && ${GITHUB_TRIGGERING_ACTOR:-} != *'[bot]' ]] ||
    skip "requires a trusted private branch on a self-hosted Linux worker"
case "$GITHUB_EVENT_NAME" in
    push) ;;
    workflow_dispatch) [[ $GITHUB_REF == "refs/heads/$DEFAULT_BRANCH" ]] || skip "manual run outside default branch" ;;
    *) skip "event outside cache policy" ;;
esac

declare -A locks=([npm]=package-lock.json [pnpm]=pnpm-lock.yaml [pip]=requirements.txt [go]=go.sum)
if [[ $PROFILE == auto ]]; then
    for tool in npm pnpm pip go; do
        [[ -f ${locks[$tool]} ]] || continue
        [[ $PROFILE == auto ]] || skip "multiple root lockfiles, select a profile"
        PROFILE=$tool
    done
fi

base="$RUNNER_TEMP/cipool-cache"
files=()
settings=()
case "$PROFILE" in
    npm)
        path="$base/npm/_cacache"
        settings=("npm_config_cache=$base/npm")
        version=$(node --version && npm --version) || skip "set up Node and npm first"
        ;;
    pnpm)
        path="$base/pnpm"
        settings=("npm_config_store_dir=$path" "PNPM_CONFIG_STORE_DIR=$path")
        version=$(node --version && pnpm --version) || skip "set up Node and pnpm first"
        ;;
    pip)
        path="$base/pip"
        settings=("PIP_CACHE_DIR=$path")
        version=$(python -V && python -m pip --version) || skip "set up Python and pip first"
        ;;
    go)
        path="$base/go"
        settings=("GOMODCACHE=$path")
        version=$(go version) || skip "set up Go first"
        files+=(go.mod)
        ;;
    next)
        path=.next/cache/turbopack
        version=$(node --version) || skip "set up Node first"
        for file in package-lock.json pnpm-lock.yaml yarn.lock bun.lock bun.lockb; do
            [[ ! -f $file ]] || files+=("$file")
        done
        (( ${#files[@]} )) || skip "missing JavaScript lockfile"
        for file in next.config.{js,mjs,ts,mts} tsconfig.json jsconfig.json postcss.config.{js,mjs,cjs,ts}; do
            [[ ! -f $file ]] || files+=("$file")
        done
        ;;
    *) skip "no supported profile or root lockfile" ;;
esac
if [[ $PROFILE != next ]]; then files+=("${locks[$PROFILE]}"); fi
case "$PROFILE" in
    npm|pnpm|next) files+=(package.json) ;;
esac
for file in "${files[@]}"; do
    [[ -f $file && ! -L $file ]] || skip "missing or symlinked $file"
done
toolchain=$(printf '%s\n' "$version" | sha256sum | cut -c1-16)
digest=$(sha256sum "${files[@]}" | sha256sum | cut -d' ' -f1)
# GitHub scopes access by repository and ref. A job saves under today's UTC date and may restore an entry saved
# today or yesterday, so a snapshot is reused for at most two UTC dates (under 48 hours).
today=$(date -u +%F)
yesterday=$(date -u -d "$today -1 day" +%F) || skip "cannot compute the previous UTC date"
[[ $today =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ && $yesterday =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] ||
    skip "unexpected UTC date"
scope="cipool-v2-$GITHUB_REPOSITORY_ID-$RUNNER_OS-$RUNNER_ARCH-$PROFILE"
key="$scope-$today-$toolchain-$digest"
# Yesterday's exact entry comes first. Its full key leaves no shorter prefix to match.
restore=("$scope-$yesterday-$toolchain-$digest")
if [[ $PROFILE == npm || $PROFILE == pnpm || $PROFILE == go ]]; then
    # Package stores are looked up by package version or content hash, so an entry saved for another lockfile still
    # supplies the packages both share. Exact match only for the others: pip also keeps wheels it built, which can
    # depend on options in the requirements file, and compiler data depends on the whole build.
    restore+=("$scope-$today-$toolchain-" "$scope-$yesterday-$toolchain-")
fi
if (( ${#settings[@]} )); then printf '%s\n' "${settings[@]}" >> "$GITHUB_ENV"; fi
{
    printf 'key=%s\npath=%s\nrestore<<CIPOOL_KEYS\n' "$key" "$path"
    printf '%s\n' "${restore[@]}"
    printf 'CIPOOL_KEYS\n'
} >> "$GITHUB_OUTPUT"
