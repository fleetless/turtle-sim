#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Runs inside the image of docker/ros.Dockerfile, started by
# `./run-tests.sh ros`: copies the mounted source into a workspace, builds it
# with colcon and runs every package's tests.
#
#   ros-tests.sh [--collect-only] [<part> ...]
#
# A part is a test file of a package colcon tests with pytest, or a package
# CMake tests, as a path from the repository's root; run-tests.sh's `--shard`
# picks them. Given parts, only those run. `--collect-only` builds, then
# prints the ids of the tests that would run, one per line on stdout, as
# `<package path>/<pytest id>`, and runs none.
set -euo pipefail

SRC=/src
WS=/ws

collect=
if [ "${1:-}" = --collect-only ]; then
    collect=1
    shift
fi

# A copy, because the source is mounted read-only and colcon writes next to
# what it builds. `cp -a` keeps the timestamps, so a workspace kept between
# runs (TURTLE_TEST_WS) rebuilds only what changed.
rm -rf "$WS/src"
mkdir -p "$WS/src/turtle-sim"
for part in ros maps fleetless; do
    if [ -e "$SRC/$part" ]; then cp -a "$SRC/$part" "$WS/src/turtle-sim/"; fi
done

cd "$WS"
# The setup files read variables they do not set first.
set +u
# shellcheck source=/dev/null
source "/opt/ros/$ROS_DISTRO/setup.bash"
set -u

if [ -n "$collect" ]; then
    # stdout is for the ids alone.
    colcon build --base-paths src/turtle-sim/ros --event-handlers console_cohesion+ >&2
else
    colcon build --base-paths src/turtle-sim/ros --event-handlers console_cohesion+
fi

set +u
# shellcheck source=/dev/null
source install/setup.bash
set -u

# Nothing outside this container may answer a test.
export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST

# What of package $1 the parts name: "whole", or its test files, one per
# line, as paths from the package; nothing when they name none of it.
parts_of() {
    local part found=
    for part in "${parts[@]}"; do
        case "$part" in
            "ros/$1") found=whole ;;
            "ros/$1/"*) [ "$found" = whole ] || found="$found${part#"ros/$1/"}"$'\n' ;;
        esac
    done
    printf '%s' "$found"
}

parts=("$@")
packages=()
if [ "${#parts[@]}" -gt 0 ] || [ -n "$collect" ]; then
    # colcon's own order, the one the whole suite runs in.
    mapfile -t packages < <(colcon list --base-paths src/turtle-sim/ros --topological-order --names-only)
    if [ "${#packages[@]}" -eq 0 ]; then
        echo "ros-tests.sh: colcon found no packages." >&2
        exit 1
    fi
fi
# A part that is no package's, or not in the copy, would run nothing and
# say nothing.
for part in "${parts[@]}"; do
    known=
    for package in "${packages[@]}"; do
        case "$part" in "ros/$package" | "ros/$package/"*) known=1 ;; esac
    done
    if [ -z "$known" ] || [ ! -e "$WS/src/turtle-sim/$part" ]; then
        echo "ros-tests.sh: '$part' is no test file or package of this workspace." >&2
        exit 2
    fi
done

if [ -n "$collect" ]; then
    # pytest from the package's directory, where colcon runs it. Its output
    # is kept whole and cut afterwards: cutting it in the pipe would end the
    # run early and fail it. `-q --collect-only` prints the ids, a blank
    # line, then a summary.
    for package in "${packages[@]}"; do
        files=()
        if [ "${#parts[@]}" -gt 0 ]; then
            which=$(parts_of "$package")
            [ -n "$which" ] || continue
            if [ "$which" != whole ]; then mapfile -t files <<< "${which%$'\n'}"; fi
        fi
        directory="src/turtle-sim/ros/$package"
        # 5: a package without tests, which has no ids to print.
        status=0
        out=$(cd "$directory" && python3 -m pytest -q --collect-only -p no:cacheprovider "${files[@]}") ||
            status=$?
        if [ "$status" -ne 0 ] && [ "$status" -ne 5 ]; then
            printf '%s\n' "$out" >&2
            exit "$status"
        fi
        printf '%s\n' "$out" | awk -v prefix="ros/$package/" 'NF == 0 { done = 1 } !done { print prefix $0 }'
    done
    exit 0
fi

# A test that takes longer than its bound ends its package's tests on the
# spot, with every thread's stack and without a name (test/conftest.py). So
# each package's tests note in this directory which test they are at, and
# take the note away when it ends: a note that is left names the test.
export TURTLE_TEST_ARMED="$WS/armed"
rm -rf "$TURTLE_TEST_ARMED"
mkdir "$TURTLE_TEST_ARMED"

# One package at a time: the launch tests measure rates.
failed=0
if [ "${#parts[@]}" -eq 0 ]; then
    colcon test --base-paths src/turtle-sim/ros --executor sequential \
        --event-handlers console_direct+ --return-code-on-test-failure || failed=$?
else
    # A part's packages one after another, each with only its files. What a
    # kept workspace holds from an earlier run of other packages is no result
    # of this one.
    rm -rf build/*/test_results build/*/pytest.xml
    for package in "${packages[@]}"; do
        which=$(parts_of "$package")
        [ -n "$which" ] || continue
        files=()
        if [ "$which" != whole ]; then
            mapfile -t files <<< "${which%$'\n'}"
            files=(--pytest-args "${files[@]}")
        fi
        colcon test --base-paths src/turtle-sim/ros --packages-select "$package" \
            --executor sequential --event-handlers console_direct+ \
            --return-code-on-test-failure "${files[@]}" || failed=$?
    done
fi

# The last word, after the packages that still ran.
for note in "$TURTLE_TEST_ARMED"/*; do
    [ -e "$note" ] || continue
    echo "ros-tests.sh: a test of ${note##*/} did not end, $(cat "$note")." \
        "If its bound ended it, every thread's stack is further up, below \"Timeout (\"." >&2
    failed=1
done
if [ "$failed" -ne 0 ]; then exit "$failed"; fi
colcon test-result --verbose
