#!/usr/bin/env bash
set -e -o pipefail
shopt -s extglob
BASE_DIR=$(realpath "$(dirname "$BASH_SOURCE")")
POOL_DIR="$(dirname "$BASE_DIR")/pool"
LIBS_DIR="$(dirname "$BASE_DIR")/libraries"
PROCESSED_DEB=$BASE_DIR/processed_deb
mkdir -p $PROCESSED_DEB
echo $POOL_DIR
Dists_DIR="$(dirname "$BASE_DIR")/dists"
REPO_JSON="$(dirname "$BASE_DIR")/repo.json"
arch_array=("aarch64" "arm" "i686" "x86_64")
components_array=($(jq -r .[].name  $REPO_JSON | tr '\n' ' '))
# Info being added into release file
ORIGIN="Termux-user-repository"
Suite="tur-packages"
Codename="tur-packages"
Architectures="aarch64 arm i686 x86_64"
Components=$(for i in "${components_array[@]}";do echo -n "$i ";done)
Description="Created with love for Termux community"

download_unprocessed_debs() {
    pushd "$BASE_DIR"
    rm -rf ./*.tar
    # Query assets first so API/network failures abort the build instead of
    # being silently treated as "no pending tarballs". Having no pending
    # tarball is not an error: dists still needs to be rebuilt and re-signed
    # from the current pool state, e.g. after manual edits to the repository.
    local pending_tars
    if ! pending_tars=$(gh release view -R termux-user-repository/tur 0.1 --json assets -q '.assets[].name | select(endswith(".tar"))'); then
        echo "failed to query pending tarballs" >&2
        popd
        return 1
    fi
    if [[ -z "$pending_tars" ]]; then
        echo "no pending tarballs to download"
        popd
        return 0
    fi
    if ! gh release download -R termux-user-repository/tur 0.1 -p "*.tar"; then
        echo "failed to download pending tarballs" >&2
        popd
        return 1
    fi
    popd
}
create_dist_structure() {
    echo "Creating dist structure"
    # remove all files and dir in dists.
    rm -rf $Dists_DIR
    mkdir -p $Dists_DIR
    mkdir -p $POOL_DIR
    mkdir -p $LIBS_DIR
    mkdir -p $Dists_DIR/$Suite
    ## component dir.
    for comp in "${components_array[@]}";do
        mkdir -p $Dists_DIR/$Suite/$comp 
        mkdir -p $Dists_DIR/$Suite/$comp/binary-{aarch64,arm,i686,x86_64}
        ## pool direcectory if not exist.
        mkdir -p $POOL_DIR/$comp
        mkdir -p $LIBS_DIR/$comp
    done



}
# add packages in pool. Not package actually, it just write packages metadata in pool.
add_package_metadata() {
    echo "Package metadata"
    cd $BASE_DIR
    rm -rf debs
    ## EXTRACT TAR FROM ZIP IF ANY
    count_zip_file=$(find . -maxdepth 1 -name "*.zip" 2> /dev/null | wc -l)
    if [ $count_zip_file != 0 ];then
        for zipped in ./*.zip;do
        unzip -o $zipped
        done
    fi
    # nullglob + array: iterate zero times when there is no new tarball.
    shopt -s nullglob
    local tar_files=(./*.tar)
    shopt -u nullglob
    for tar_file in "${tar_files[@]}"; do
        echo "processing $tar_file"
        rm -rf debs
        tar -xf "$tar_file"
        
        local repo_component
        for repo_component in "${components_array[@]}"; do
            if [[ ! -f "debs/built_${repo_component}_packages.txt" ]]; then
                continue
            fi
            if [[ -z "$(cat "debs/built_${repo_component}_packages.txt")" ]]; then
                continue
            fi

            shopt -s nullglob
            local deb_path deb_file deb_file_after_sed
            for deb_path in $(cat "debs/built_${repo_component}_packages.txt" | sed -E 's/(..*)/debs\/\1_\*.deb debs\/\1-static_\*.deb/g'); do
                [[ -f "$deb_path" ]] || continue
                deb_file=$(basename "$deb_path")
                deb_file_after_sed="$(echo "$deb_file" | sed 's/[^\a-zA-Z0-9._+-]/./g')"
                echo "scanning $deb_file"
                dpkg-scanpackages "$deb_path" >| "$POOL_DIR/$repo_component/$deb_file"
                ## update Filename: indices to relative path
                sed -i "/Filename:/c\Filename: pool/$repo_component/$deb_file_after_sed" "$POOL_DIR/$repo_component/$deb_file"
                echo "extracting libraries for $deb_file"
                python3 "$BASE_DIR/extract_libraries.py" extract "$deb_path" \
                    --component "$repo_component" \
                    -o "$LIBS_DIR/$repo_component/${deb_file%.deb}.json"
                mv -f "$deb_path" "$PROCESSED_DEB"
            done
            shopt -u nullglob
        done
    done
}
remove_old_version() {
    echo "Removing Old version debfiles....."
    local comp deb base pkg rest ver arch key
    local -A latest_ver latest_file all_ver
    local -a files
    for comp in "${components_array[@]}"; do
        cd "$POOL_DIR/$comp"
        latest_ver=()
        latest_file=()
        all_ver=()
        shopt -s nullglob
        files=(./*.deb)
        shopt -u nullglob

        # Pass 1: keep latest version per (package_name, arch) so a single
        # architecture arriving first does not wipe older builds of other arches.
        for deb in "${files[@]}"; do
            base="${deb#./}"
            if [[ "$base" != *_*_*.deb ]]; then
                echo "skip unrecognized pool file: $comp/$base" >&2
                continue
            fi
            pkg="${base%%_*}"
            rest="${base#*_}"
            ver="${rest%%_*}"
            arch="${rest#*_}"
            arch="${arch%.deb}"
            if [[ -z "$pkg" || -z "$ver" || -z "$arch" ]]; then
                echo "skip unrecognized pool file: $comp/$base" >&2
                continue
            fi

            key="${pkg}"$'\x1f'"${arch}"
            if [[ -z "${latest_ver[$key]:-}" ]]; then
                latest_ver["$key"]="$ver"
                latest_file["$key"]="$base"
            elif [[ "$ver" != "${latest_ver[$key]}" ]]; then
                if dpkg --compare-versions "$ver" gt "${latest_ver[$key]}"; then
                    echo "Removing old $comp/${latest_file[$key]} (superseded by $ver)"
                    rm -f -- "${latest_file[$key]}"
                    latest_ver["$key"]="$ver"
                    latest_file["$key"]="$base"
                else
                    echo "Removing old $comp/$base (superseded by ${latest_ver[$key]})"
                    rm -f -- "$base"
                fi
            fi
        done

        # Pass 2: if a package switched to arch=all with a newer version,
        # remove older arch-specific stubs superseded by it.
        for key in "${!latest_ver[@]}"; do
            pkg="${key%%$'\x1f'*}"
            arch="${key#*$'\x1f'}"
            if [[ "$arch" == "all" ]]; then
                all_ver["$pkg"]="${latest_ver[$key]}"
            fi
        done
        for key in "${!latest_ver[@]}"; do
            pkg="${key%%$'\x1f'*}"
            arch="${key#*$'\x1f'}"
            if [[ "$arch" != "all" && -n "${all_ver[$pkg]:-}" ]]; then
                if dpkg --compare-versions "${latest_ver[$key]}" lt "${all_ver[$pkg]}"; then
                    echo "Removing old $comp/${latest_file[$key]} (superseded by all ${all_ver[$pkg]})"
                    rm -f -- "${latest_file[$key]}"
                fi
            fi
        done
    done
}

prune_orphan_libraries() {
    echo "Pruning orphan library metadata..."
    python3 "$BASE_DIR/extract_libraries.py" prune \
        --pool-dir "$POOL_DIR" \
        --libraries-dir "$LIBS_DIR" \
        --components "${components_array[@]}"
}

create_packages() {
    echo "creating package file. "
    local comp arch packages_file f
    local -a deb_files sorted_files
    for comp in "${components_array[@]}"; do
        echo "creating packages for $comp components"
        cd "$POOL_DIR/$comp"
        for arch in "${arch_array[@]}"; do
            packages_file="$Dists_DIR/$Suite/$comp/binary-${arch}/Packages"
            shopt -s nullglob
            deb_files=(./*_"${arch}".deb ./*_all.deb)
            shopt -u nullglob
            echo "$comp $arch: ${#deb_files[@]} package(s)"
            if [[ ${#deb_files[@]} -eq 0 ]]; then
                : >| "$packages_file"
            else
                sorted_files=()
                while IFS= read -r -d '' f; do
                    sorted_files+=("$f")
                done < <(printf '%s\0' "${deb_files[@]}" | LC_ALL=C sort -z)
                cat -- "${sorted_files[@]}" >| "$packages_file"
            fi

            # -n: deterministic output (no embedded timestamp), so unchanged
            # indexes stay byte-identical between runs.
            gzip -9nkf "$packages_file"
            echo "packages file created for $comp $arch"
        done
    done
}

create_libraries() {
    echo "Creating libraries index files..."
    python3 "$BASE_DIR/extract_libraries.py" build-index \
        --libraries-dir "$LIBS_DIR" \
        --dists-suite-dir "$Dists_DIR/$Suite" \
        --components "${components_array[@]}" \
        --arches "${arch_array[@]}"
}

add_general_info() {
    release_file_path=$1
    date_=$(date -uR)
    Arch=$2
    if [ $Arch == "all" ];then
        Arch=$Architectures
    fi
    cat > $release_file_path <<-EOF
Origin: $ORIGIN $Codename
Label: $ORIGIN $Codename
Suite: $Suite
Codename: $Codename
Date: $date_
Architectures: $Arch
Components: $Components
Description: $Description
EOF
}

generate_release_file() {
    r_file=$Dists_DIR/$Suite/Release
    rm -f $r_file
    touch $r_file
    cd $Dists_DIR/$Suite

    # add general info in main release file
    add_general_info $r_file "all"
    sums_array=("MD5" "SHA1" "SHA256" "SHA512")
    
    for sum in "${sums_array[@]}";do
        case $sum in
            MD5) 
                checksum=md5sum
                ;;
            SHA1)
                checksum=sha1sum
                ;;
            SHA256)
                checksum=sha256sum
                ;;
            SHA512)
                checksum=sha512sum
                ;;
            *)
                echo '...'
                exit 1
        esac
        echo "processing $sum"
        echo "${sum}:" >> $r_file
        for file in $(find $Components -type f | LC_ALL=C sort);do
            generated_sum=$($checksum $file | cut -d' ' -f1 )
            filename_and_size=$(wc -c $file)
            echo " $generated_sum $filename_and_size" >> $r_file
            done
    done
            

}
sign_release_file() {
    cd "$Dists_DIR/$Suite"
    local gpg_key="${GPG_KEY_ID:-43EEC3A2934343315717FF6F6A5C550C260667D1}"
    if [[ -n "${SEC_KEY:-}" ]]; then
        local tmp_gnupghome
        tmp_gnupghome=$(mktemp -d)
        chmod 700 "$tmp_gnupghome"
        trap "GNUPGHOME='$tmp_gnupghome' gpgconf --kill gpg-agent 2>/dev/null || true; rm -rf '$tmp_gnupghome'" EXIT RETURN
        export GNUPGHOME="$tmp_gnupghome"
        echo "Importing key"
        if printf '%s' "$SEC_KEY" | base32 --decode | gpg --import --batch --yes; then
            echo "*********key imported successfully********"
        else
            echo "Issues while importing private key" >&2
            return 1
        fi
    fi
    echo "Signing Release file"
    printf '%s' "${SEC_PASS:-}" | tr -d '[:space:]' | base32 --decode | \
        gpg --passphrase-fd 0 --batch --yes --pinentry-mode loopback -u "$gpg_key" -bao ./Release.gpg Release
    printf '%s' "${SEC_PASS:-}" | tr -d '[:space:]' | base32 --decode | \
        gpg --passphrase-fd 0 --batch --yes --pinentry-mode loopback -u "$gpg_key" --clear-sign --output InRelease Release
}
download_unprocessed_debs
create_dist_structure
add_package_metadata
remove_old_version
prune_orphan_libraries
create_packages
create_libraries
generate_release_file
sign_release_file
