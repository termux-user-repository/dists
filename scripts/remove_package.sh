#!/usr/bin/env bash
set -e -o pipefail

## Remove a package from the repository pool WITHOUT touching dists/.
##
## This only drops the package metadata stubs:
##   - pool/<component>/<pkg>_<version>_<arch>.deb
##   - libraries/<component>/<pkg>_<version>_<arch>.json (if present)
##
## dists/ (Packages(.gz), Release, InRelease, Release.gpg) is intentionally
## left untouched so the published Release checksums remain valid with zero
## Hash Sum mismatch window. Trigger the auto-build workflow
## (workflow_dispatch) after pushing so CI atomically rebuilds and re-signs
## dists/ from the updated pool/.
##
## Usage: scripts/remove_package.sh <package-name> [component]

BASE_DIR=$(realpath "$(dirname "$BASH_SOURCE")")
POOL_DIR="$(dirname "$BASE_DIR")/pool"
LIBS_DIR="$(dirname "$BASE_DIR")/libraries"
REPO_JSON="$(dirname "$BASE_DIR")/repo.json"

all_components=($(jq -r '.[].name' "$REPO_JSON"))

usage() {
    echo "Usage: $(basename "$0") <package-name> [component]" >&2
    echo "  <package-name>  exact package name (e.g. foo, not foo-static)" >&2
    echo "  [component]     optional: one of: ${all_components[*]}" >&2
    exit 2
}

[[ $# -ge 1 && $# -le 2 ]] || usage
package_name="$1"

name_re='^[a-zA-Z0-9][a-zA-Z0-9.+~-]*$'
if [[ ! $package_name =~ $name_re ]]; then
    echo "invalid package name: $package_name" >&2
    exit 2
fi

if [[ $# -eq 2 ]]; then
    components=("$2")
    if ! printf '%s\n' "${all_components[@]}" | grep -qx "$2"; then
        echo "unknown component: $2 (known: ${all_components[*]})" >&2
        exit 2
    fi
else
    components=("${all_components[@]}")
fi

removed_stubs=()
removed_lib_stubs=()
for comp in "${components[@]}"; do
    pool_comp_dir="$POOL_DIR/$comp"
    [[ -d "$pool_comp_dir" ]] || continue

    shopt -s nullglob
    stubs=("$pool_comp_dir/${package_name}_"*.deb)
    lib_stubs=("$LIBS_DIR/$comp/${package_name}_"*.json)
    shopt -u nullglob
    if [[ ${#stubs[@]} -eq 0 && ${#lib_stubs[@]} -eq 0 ]]; then
        continue
    fi

    if [[ ${#stubs[@]} -gt 0 ]]; then
        echo "[$comp] removing pool entries:"
        printf '  %s\n' "${stubs[@]##*/}"
        rm -f "${stubs[@]}"
        removed_stubs+=("${stubs[@]##*/}")
    fi

    if [[ ${#lib_stubs[@]} -gt 0 ]]; then
        echo "[$comp] removing library metadata entries:"
        printf '  %s\n' "${lib_stubs[@]##*/}"
        rm -f "${lib_stubs[@]}"
        removed_lib_stubs+=("${lib_stubs[@]##*/}")
    fi
done

if [[ ${#removed_stubs[@]} -eq 0 && ${#removed_lib_stubs[@]} -eq 0 ]]; then
    echo "no pool entry found for package: $package_name" >&2
    exit 1
fi

echo
echo "removed ${#removed_stubs[@]} pool entry(ies) and ${#removed_lib_stubs[@]} library entry(ies) for '$package_name'"

## Hint about related packages (e.g. <pkg>-static, <pkg>-data) that are
## still around; they are separate packages and must be removed explicitly.
shopt -s nullglob
related=()
for comp in "${components[@]}"; do
    for stub in "$POOL_DIR/$comp/${package_name}-"*; do
        related+=("$comp/${stub##*/}")
    done
done
shopt -u nullglob
if [[ ${#related[@]} -gt 0 ]]; then
    echo
    echo "note: related packages are still present, remove them explicitly if intended:"
    printf '  %s\n' "${related[@]}"
fi

echo
echo "dists/ was left untouched so existing signatures stay valid until CI rebuilds."
echo "Next steps:"
if [[ ${#removed_lib_stubs[@]} -gt 0 ]]; then
    echo "  1. git add pool libraries && git commit -m 'Remove $package_name' && git push"
else
    echo "  1. git add pool && git commit -m 'Remove $package_name' && git push"
fi
echo "  2. trigger the auto-build workflow (workflow_dispatch) to rebuild and re-sign dists"
