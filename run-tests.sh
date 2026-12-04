#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Everything in Docker, so nobody needs ROS, Python packages or Node on the
# host. In CI, verify also reads the commit messages, with Node on the runner.
#
#   ./run-tests.sh [lint|unit|ros|yaml|image|all]     (default: all)
#   ./run-tests.sh ros [--shard <i>/<N>] [--collect-only]
#
#   lint    ruff, shellcheck and actionlint
#   unit    pytest on the simulation core and the cameras' renderers, in plain
#           Python without ROS
#   ros     colcon build and colcon test in ROS 2 Jazzy
#   yaml    the shipped fleetless.yaml against the contracts schema, and
#           the release script's tests
#   image   builds the image, runs its smoke test and brings
#           docker-compose.yaml up against it
#
# `ros` takes two options, for CI's machines (.github/workflows/verify.yml):
#   --shard <i>/<N>   runs the i-th of N parts of the ROS tests. The parts are
#                     cut from the test files found on every run, so a new
#                     file lands in exactly one part with no list to update
#                     ("Shards", below)
#   --collect-only    builds, then prints the tests' ids, one per line on
#                     stdout, and runs none; with --shard, the part's
#
# Names, for a machine that is shared:
#   TURTLE_TEST_IMAGE   image tag to build (default turtle-sim:test); the test
#                       images are this name with -unit and -ros appended
#   TURTLE_TEST_NAME    container name prefix (default turtle-sim-test)
#   TURTLE_TEST_PORT    host port of the smoke test (default 8765); the
#                       Compose file's test takes the one above it
#   TURTLE_TEST_WS      a Docker volume that keeps the colcon workspace
#                       between runs of `ros` (default: none, a clean build)
set -euo pipefail
cd "$(dirname "$0")"

IMAGE=${TURTLE_TEST_IMAGE:-turtle-sim:test}
NAME=${TURTLE_TEST_NAME:-turtle-sim-test}

mode=${1:-all}
if [ "$#" -gt 0 ]; then shift; fi

# ros's options. Any other mode takes none, and ignores what follows it as it
# always has, but refuses these two by name: a part or a collection asked of
# it would otherwise run everything without a word.
shard=
shard_given=
collect=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --shard | --shard=* | --collect-only)
            if [ "$mode" != ros ]; then
                echo "run-tests.sh: ${1%%=*} is an option of ros, not of $mode." >&2
                exit 2
            fi
            ;;
        *)
            if [ "$mode" = ros ]; then
                echo "run-tests.sh: ros takes --shard <i>/<N> and --collect-only, not '$1'." >&2
                exit 2
            fi
            shift
            continue
            ;;
    esac
    case "$1" in
        --shard)
            if [ "$#" -lt 2 ]; then
                echo "run-tests.sh: --shard needs <i>/<N>, e.g. --shard 2/3." >&2
                exit 2
            fi
            shard=$2 shard_given=1
            shift 2
            ;;
        --shard=*)
            shard=${1#--shard=} shard_given=1
            shift
            ;;
        --collect-only)
            collect=1
            shift
            ;;
    esac
done

# Shards. CI runs the ROS tests as N parts on N machines, because one machine
# runs them one at a time: the launch tests measure rates, and two beside each
# other would slow each other down. Every part builds the whole workspace and
# runs its own share of the tests.
#
# A part is whole test files of the packages colcon tests with pytest, and
# whole packages of those CMake tests (fleetless_turtle_msgs): ctest runs what
# the package's CMakeLists.txt names, not files a part picks. Each file weighs
# the seconds tools/ros-test-weights.txt gives it; a file it does not name
# weighs the mean of those it does, so it still runs, in exactly one part.
# Heaviest first, each goes to the part with the least so far (ties: the lower
# part). The same checkout cuts the same parts on every machine, which is what
# lets CI's `ros-shards` job collect every part and check that they add up to
# the whole suite, id for id.

# One line per test file: "<what a part takes> <file>". What a part takes is
# the file itself, or for a CMake package the package.
ros_test_files() {
    local package
    for package in ros/*/; do
        package=${package%/}
        [ -f "$package/package.xml" ] || continue
        # pytest's own default file patterns, and the directories it does not
        # walk into, so find and pytest agree on what a test file is.
        find "$package" \( -name '.*' -o -name node_modules -o -name build \) -prune -o \
            -type f \( -name 'test_*.py' -o -name '*_test.py' \) -print |
            if [ -f "$package/CMakeLists.txt" ]; then
                sed "s|^|$package |"
            else
                awk '{ print $0, $0 }'
            fi
    done
}

# "<seconds> <what a part takes>", one line for each of what part $1 of $2
# takes, heaviest first.
ros_shard() {
    local weights=tools/ros-test-weights.txt
    [ -r "$weights" ] || weights=/dev/null
    ros_test_files | LC_ALL=C awk -v weights="$weights" '
        FILENAME == weights {
            if ($1 ~ /^[0-9]+$/ && NF == 2) {
                w[$2] = $1 < 1 ? 1 : $1
                sum += w[$2]
                named++
            }
            next
        }
        {
            if (!($1 in seen)) { seen[$1] = 1; order[++count] = $1 }
            if ($2 in w) known[$1] += w[$2]; else unknown[$1]++
        }
        END {
            mean = named ? int(sum / named + 0.5) : 1
            if (mean < 1) mean = 1
            for (i = 1; i <= count; i++) print known[order[i]] + unknown[order[i]] * mean, order[i]
        }
    ' "$weights" - | LC_ALL=C sort -k1,1nr -k2,2 | LC_ALL=C awk -v want="$1" -v n="$2" '
        {
            best = 1
            for (s = 2; s <= n; s++) if (load[s] + 0 < load[best] + 0) best = s
            load[best] += $1
            if (best == want) print $1, $2
        }
    '
}

# What ros-tests.sh is handed after its own name. Nothing, without an option:
# the suite, as it always ran.
ros_args=()
if [ -n "$collect" ]; then ros_args+=(--collect-only); fi
if [ -n "$shard_given" ]; then
    shard_index=${shard%%/*}
    shard_count=${shard#*/}
    shard_ok=1
    case "$shard" in */*) ;; *) shard_ok= ;; esac
    for number in "$shard_index" "$shard_count"; do
        case "$number" in '' | 0* | *[!0-9]* | ???*) shard_ok= ;; esac
    done
    if [ -n "$shard_ok" ] && [ "$shard_index" -gt "$shard_count" ]; then shard_ok=; fi
    if [ -z "$shard_ok" ]; then
        echo "run-tests.sh: --shard wants <i>/<N>, 1 <= i <= N <= 99, e.g. 2/3; got '$shard'." >&2
        exit 2
    fi
    shard_list=$(ros_shard "$shard_index" "$shard_count")
    shard_seconds=0
    while read -r seconds part; do
        [ -n "$part" ] || continue
        ros_args+=("$part")
        shard_seconds=$((shard_seconds + seconds))
    done <<< "$shard_list"
    shard_parts=$((${#ros_args[@]} - ${collect:-0}))
    if [ "$shard_parts" -eq 0 ]; then
        echo "run-tests.sh: ros part $shard has nothing to run: there are fewer test files than parts." >&2
        exit 2
    fi
    echo "run-tests.sh: ros part $shard, about ${shard_seconds}s by tools/ros-test-weights.txt:" >&2
    for part in "${ros_args[@]:${collect:-0}}"; do echo "run-tests.sh:   $part" >&2; done
fi

docker info > /dev/null 2>&1 || {
    echo "run-tests.sh: docker does not answer. Start it, or join the docker group." >&2
    exit 2
}

build_unit_image() {
    docker build -q -t "$IMAGE-unit" -f docker/unit.Dockerfile docker > /dev/null
}

run_lint() {
    build_unit_image
    docker run --rm --name "$NAME-lint" -v "$PWD:/src:ro" -w /src "$IMAGE-unit" sh -euc '
        ruff check --no-cache .
        ruff format --no-cache --check .
        # Every file with a shell shebang, and the one that is only sourced.
        { grep -rlE "^#!.*[/ ](ba)?sh( |$)" run-tests.sh docker scripts; ls docker/*.sh; } \
            | sort -u | xargs shellcheck
        if [ -d .github/workflows ]; then actionlint; fi
    '
}

run_unit() {
    build_unit_image
    # The core's own tests, the renderers', and the ones that hold the
    # repository together (the shipped map against its script). The same
    # core and renderer tests run again under `ros`, there against Ubuntu's
    # numpy and OpenCV.
    docker run --rm --name "$NAME-unit" -v "$PWD:/src:ro" -w /src \
        -e PYTHONPATH=/src/ros/fleetless_turtle_sim:/src/ros/fleetless_turtle_cameras \
        -e PYTHONDONTWRITEBYTECODE=1 \
        "$IMAGE-unit" python -m pytest -q -p no:cacheprovider --import-mode=importlib \
        ros/fleetless_turtle_sim/test/core ros/fleetless_turtle_cameras/test/render test
}

run_ros() {
    docker build -q -t "$IMAGE-ros" -f docker/ros.Dockerfile . > /dev/null
    local workspace=()
    if [ -n "${TURTLE_TEST_WS:-}" ]; then workspace=(-v "$TURTLE_TEST_WS:/ws"); fi
    docker run --rm --name "$NAME-ros" -v "$PWD:/src:ro" "${workspace[@]}" "$IMAGE-ros" \
        /src/docker/ros-tests.sh "${ros_args[@]}"
}

run_yaml() {
    # What runs on Node: the shipped fleetless.yaml against the schema of
    # the pinned @fleetless/contracts, and the release script's own tests,
    # which play through a git history in a temporary directory. A copy,
    # because the source is mounted read-only and pnpm installs beside it.
    docker run --rm --name "$NAME-yaml" -v "$PWD:/src:ro" node:22-bookworm bash -euc '
        mkdir /work && cd /work
        cp -r /src/package.json /src/pnpm-lock.yaml /src/scripts /src/fleetless /src/.github .
        corepack enable
        pnpm install --frozen-lockfile
        node scripts/validate-fleetless-yaml.mjs
        node --test --test-reporter=spec ".github/release/*.test.mjs"
    '
}

run_image() {
    docker build -t "$IMAGE" .
    SMOKE_NAME="$NAME-smoke" SMOKE_PORT="${TURTLE_TEST_PORT:-8765}" docker/smoke-test.sh "$IMAGE"
    # docker-compose.yaml against the same image, one port up: that test
    # moves the view away from its own port, so it needs another.
    COMPOSE_TEST_NAME="$NAME-compose" COMPOSE_TEST_PORT="$((${TURTLE_TEST_PORT:-8765} + 1))" \
        docker/compose-test.sh "$IMAGE"
}

run() {
    echo "run-tests.sh: $1" >&2
    "run_$1"
    echo "run-tests.sh: $1 passed" >&2
}

case "$mode" in
    lint | unit | ros | yaml | image) run "$mode" ;;
    all)
        for each in lint unit ros yaml image; do run "$each"; done
        echo "run-tests.sh: all passed (lint, unit, ros, yaml, image)" >&2
        ;;
    *)
        echo "run-tests.sh: unknown mode '$mode'. One of: lint, unit, ros, yaml, image, all." >&2
        exit 2
        ;;
esac
