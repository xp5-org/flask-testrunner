#!/bin/bash
# Compose the source tree of a stacked build slot: PARENT["slot_stacks"] in a container's __testparent__.py
# says a slot is one or more branches of the same fork laid over a base slot, and a "Build <slot>" run builds
# all the layers together. buildhelper.apply_slot_stack points the build at WORKDIR, and runsession runs this
# before step 1.
#
#   slotstack_compose.sh BASE_SLOT BASE FORK_BASE WORKDIR LAYER...
#
# BASE      the base slot's checkout, for example GIT_SRC_DIR/A/86Box. Its HEAD and its
#           uncommitted changes, untracked files included, go in as it sits.
# FORK_BASE the ref every branch layer is cut from in its own repo, for example origin/master.
# WORKDIR   the composed tree. It is a scratch repo whose object store borrows the base's and
#           every branch's through relative alternates, so no checkout is copied or written and
#           any host that mounts the share at another path can use the tree.
# LAYER     applied in the order given, each one of:
#           SLOT=PATH  a branch slot's checkout, for example C=GIT_SRC_DIR/C/86Box. Everything it
#                      holds over FORK_BASE goes on top: its commits since the merge base with
#                      FORK_BASE, its uncommitted changes and its untracked files.
#           glue=PATH  a patch, for code that only builds with the layers before it.
#
# A layer that does not apply fails the script with the conflicting files listed, and WORKDIR keeps
# the last tree that composed. Only files whose content changed are rewritten, so an incremental
# build stays incremental. Two hosts composing the same WORKDIR take turns through a lock dir.
# WORKDIR/.git/compose_layers.json records each layer for the build tracker.
set -euo pipefail
export PATH="/opt/homebrew/bin:/ucrt64/bin:/usr/bin:$PATH"

[ $# -ge 5 ] || { echo "usage: $0 BASE_SLOT BASE FORK_BASE WORKDIR LAYER..."; exit 2; }
base_slot=$1 base=${2%/} fork_base=$3 work=${4%/}
shift 4
git() { command git -c safe.directory='*' -c core.safecrlf=false -c core.autocrlf=false "$@"; }
die() { echo "COMPOSE FAILED: $*"; exit 1; }

git -C "$base" rev-parse --git-dir >/dev/null 2>&1 || die "$base is not a git checkout"
base_url=$(git -C "$base" config --get remote.origin.url || true)
trees=() kinds=()
for arg in "$@"; do
    name=${arg%%=*} path=${arg#*=}
    [ "$name" != "$arg" ] && [ -n "$path" ] || die "layer must be SLOT=PATH or glue=PATH: $arg"
    path=${path%/}
    if [ "$name" = glue ]; then
        [ -f "$path" ] || die "glue patch missing: $path"
    else
        git -C "$path" rev-parse --git-dir >/dev/null 2>&1 || die "$path is not a git checkout"
        url=$(git -C "$path" config --get remote.origin.url || true)
        [ "$url" = "$base_url" ] || die "different forks: $base has origin $base_url, $path has $url"
    fi
    kinds+=("$name") trees+=("$path")
done

mkdir -p "$(dirname "$work")"
lock="$work.compose.lock"
for i in $(seq 1 600); do
    mkdir "$lock" 2>/dev/null && break
    if [ -n "$(find "$lock" -maxdepth 0 -mmin +30 2>/dev/null)" ]; then
        echo "removing a stale compose lock: $lock"; rmdir "$lock" 2>/dev/null || true; continue
    fi
    [ "$i" = 1 ] && echo "waiting for another host composing $work"
    sleep 2
done
[ -d "$lock" ] || die "could not take the compose lock $lock"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"; rmdir "$lock" 2>/dev/null || true' EXIT

mkdir -p "$work"
if ! git -C "$work" rev-parse --git-dir >/dev/null 2>&1 || [ "$(git -C "$work" rev-parse --show-toplevel)" != "$(cd "$work" && pwd -P)" ]; then
    git init -q "$work"
fi
# Hosts mount the share with their own inode numbers and ctimes, so git's full stat check sees every file
# changed when another host wrote the index, and the checkout below rewrote the whole tree: a host compiling
# from it got stale NFS handles, and every build recompiled everything. mtime and size agree across hosts.
git -C "$work" config core.checkStat minimal
git -C "$work" config core.trustctime false
wgit=$(cd "$work" && cd "$(git rev-parse --git-dir)" && pwd -P)
objdir() { echo "$(cd "$1" && cd "$(git rev-parse --git-common-dir)" && pwd -P)/objects"; }
alts=("$(objdir "$base")")
for i in "${!kinds[@]}"; do
    [ "${kinds[$i]}" = glue ] || alts+=("$(objdir "${trees[$i]}")")
done
python3 - "$wgit/objects" "${alts[@]}" > "$wgit/objects/info/alternates" <<'EOF'
import os, sys
for a in sys.argv[2:]:
    print(os.path.relpath(a, sys.argv[1]).replace(os.sep, "/"))
EOF

# Writes to $2 the patch that turns commit $3 into checkout $1's working tree, untracked files included.
layer_patch() {
    local repo=$1 out=$2 from=$3 f
    git -C "$repo" diff --binary "$from" > "$out"
    git -C "$repo" ls-files -z --others --exclude-standard | while IFS= read -r -d '' f; do
        (cd "$repo" && git diff --binary --no-index /dev/null "$f" || true) >> "$out"
    done
}
dirty() { [ -n "$(git -C "$1" status --porcelain)" ] && echo 1 || echo 0; }

base_sha=$(git -C "$base" rev-parse HEAD)
base_branch=$(git -C "$base" rev-parse --abbrev-ref HEAD)
layer_patch "$base" "$tmp/base.patch" "$base_sha"
echo "base:   $base_slot $base @ $base_branch ${base_sha:0:9}"
printf '[{"slot": "%s", "role": "base", "path": "%s", "branch": "%s", "sha": "%s", "dirty": %s}' \
    "$base_slot" "$base" "$base_branch" "$base_sha" "$(dirty "$base")" > "$tmp/layers.json"
msg="compose $base_slot ${base_sha:0:9}"
for i in "${!kinds[@]}"; do
    name=${kinds[$i]} path=${trees[$i]}
    if [ "$name" = glue ]; then
        cp "$path" "$tmp/layer$i.patch"
        echo "glue:   $path"
        printf ', {"role": "glue", "path": "%s"}' "$path" >> "$tmp/layers.json"
        continue
    fi
    sha=$(git -C "$path" rev-parse HEAD)
    branch=$(git -C "$path" rev-parse --abbrev-ref HEAD)
    fork_sha=$(git -C "$path" rev-parse --verify "$fork_base^{commit}") || die "$fork_base is not a ref in $path"
    mb=$(git -C "$path" merge-base "$sha" "$fork_sha")
    layer_patch "$path" "$tmp/layer$i.patch" "$mb"
    echo "branch: $name $path @ $branch ${sha:0:9} over $fork_base ${mb:0:9}"
    echo "  $name layer files:"
    git apply --numstat "$tmp/layer$i.patch" | awk '{print "    " $3}'
    printf ', {"slot": "%s", "role": "branch", "path": "%s", "branch": "%s", "sha": "%s", "dirty": %s, "fork_base": "%s", "merge_base": "%s"}' \
        "$name" "$path" "$branch" "$sha" "$(dirty "$path")" "$fork_base" "$mb" >> "$tmp/layers.json"
    msg="$msg + $name ${sha:0:9}"
done
echo "]" >> "$tmp/layers.json"

export GIT_INDEX_FILE="$tmp/compose.index"
git -C "$work" read-tree "$base_sha"
apply_layer() {
    local name=$1 patch=$2
    [ -s "$patch" ] || return 0
    if ! git -C "$work" apply --cached --binary --3way "$patch" > "$tmp/apply.log" 2>&1; then
        cat "$tmp/apply.log"
        echo "conflicting files in the $name layer:"
        { git -C "$work" ls-files -u | cut -f2
          sed -n 's/^error: \(.*\): patch does not apply$/\1/p' "$tmp/apply.log"; } | sort -u | sed 's/^/  /'
        die "the $name layer does not apply"
    fi
}
apply_layer base "$tmp/base.patch"
for i in "${!kinds[@]}"; do
    apply_layer "${kinds[$i]}" "$tmp/layer$i.patch"
done
tree=$(git -C "$work" write-tree)
unset GIT_INDEX_FILE

commit=$(git -C "$work" -c user.name=compose -c user.email=compose@localhost commit-tree "$tree" -m "$msg")
old_tree=$(git -C "$work" rev-parse -q --verify 'HEAD^{tree}' || true)
git -C "$work" update-index -q --refresh >/dev/null 2>&1 || true
if [ "$old_tree" = "$tree" ] && git -C "$work" diff-files --quiet 2>/dev/null; then
    echo "tree unchanged, no file rewritten"
else
    git -C "$work" read-tree -u --reset "$tree"
fi
git -C "$work" update-ref --no-deref HEAD "$commit"

python3 - "$tmp/layers.json" "$wgit/compose_layers.json" "$base_url" "$tree" <<'EOF'
import json, sys
layers = json.load(open(sys.argv[1]))
json.dump({"fork": sys.argv[3], "tree": sys.argv[4], "layers": layers}, open(sys.argv[2], "w"), indent=1)
EOF
echo "composed tree ${tree:0:9} in $work"
