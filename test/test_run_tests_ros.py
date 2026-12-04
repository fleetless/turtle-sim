# SPDX-License-Identifier: Apache-2.0
"""What `./run-tests.sh ros` hands Docker, and what docker/ros-tests.sh
hands colcon.

Both scripts run for real, from copies, with stand-ins first on PATH that
write down their arguments and run nothing: `docker` for run-tests.sh,
`colcon` for ros-tests.sh. ros-tests.sh works in /src and /ws and sources
ROS from /opt/ros, so its copy has those three paths pointed into a
temporary directory; the test checks that each stands in the script exactly
once before it replaces it.

What is pinned is the command line: a CI job that runs the suite and a
person who runs it on their machine must get the same build and the same
tests.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# One record per call: a marker line, then one argument per line.
STAND_IN_DOCKER = """#!/bin/sh
{ echo '>>> docker'; for a in "$@"; do printf '%s\\n' "$a"; done; } >> "$STAND_IN_LOG"
exit 0
"""

# The same record, then what the call does to the workspace: a build leaves
# the setup file the script sources next and says something on stdout, a
# list names STAND_IN_PACKAGES, a test may leave a test's note
# (STAND_IN_ARMED) and may fail (STAND_IN_TEST_STATUS, or STAND_IN_FAILING
# for that package).
STAND_IN_COLCON = """#!/bin/sh
{ echo '>>> colcon'; for a in "$@"; do printf '%s\\n' "$a"; done; } >> "$STAND_IN_LOG"
case "$1" in
    build) mkdir -p install && : > install/setup.bash && echo "colcon build says this" ;;
    list) for p in ${STAND_IN_PACKAGES:-}; do echo "$p"; done ;;
    test)
        {
            echo '>>> env'
            echo "ROS_AUTOMATIC_DISCOVERY_RANGE=$ROS_AUTOMATIC_DISCOVERY_RANGE"
            echo "TURTLE_TEST_ARMED=$TURTLE_TEST_ARMED"
            echo "pwd=$PWD"
        } >> "$STAND_IN_LOG"
        if [ -n "${STAND_IN_ARMED:-}" ]; then
            echo "test_a.py::test_b" > "$TURTLE_TEST_ARMED/$STAND_IN_ARMED"
        fi
        case " $* " in
            *" --packages-select ${STAND_IN_FAILING:-none} "*) exit 1 ;;
        esac
        exit "${STAND_IN_TEST_STATUS:-0}" ;;
esac
exit 0
"""

# Read by the scripts when set; unset here, so the machine's own values
# cannot change what they do.
SCRIPT_ENV = ("TURTLE_TEST_IMAGE", "TURTLE_TEST_NAME", "TURTLE_TEST_PORT", "TURTLE_TEST_WS")


def records(log: Path) -> list[list[str]]:
    """The stand-ins' calls, each `[program, argument, ...]`."""
    found: list[list[str]] = []
    if log.exists():
        for line in log.read_text().splitlines():
            if line.startswith(">>> "):
                found.append([line[4:]])
            else:
                found[-1].append(line)
    return found


def stand_in(bin_dir: Path, name: str, text: str) -> None:
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / name
    path.write_text(text)
    path.chmod(0o755)


def environment(bin_dir: Path, log: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in SCRIPT_ENV}
    env.update(PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}", STAND_IN_LOG=str(log))
    env.update(extra)
    return env


# --- run-tests.sh ---------------------------------------------------------------


def run_tests(tmp_path: Path, *args: str, **env: str):
    """run-tests.sh from a copy of its own; returns the process and the
    `docker` calls without the first, `docker info`."""
    tree = tmp_path / "tree"
    tree.mkdir()
    shutil.copy2(ROOT / "run-tests.sh", tree / "run-tests.sh")
    bin_dir, log = tmp_path / "bin", tmp_path / "docker.log"
    stand_in(bin_dir, "docker", STAND_IN_DOCKER)
    r = subprocess.run(
        ["bash", str(tree / "run-tests.sh"), *args],
        cwd=tree,
        env=environment(bin_dir, log, **env),
        capture_output=True,
        text=True,
        timeout=60,
    )
    calls = records(log)
    assert calls[:1] == [["docker", "info"]], calls
    return r, tree, [c[1:] for c in calls[1:]]


def test_ros_builds_its_image_and_runs_ros_tests_in_it(tmp_path):
    r, tree, calls = run_tests(tmp_path, "ros")
    assert r.returncode == 0, r.stderr
    assert calls == [
        ["build", "-q", "-t", "turtle-sim:test-ros", "-f", "docker/ros.Dockerfile", "."],
        [
            "run", "--rm", "--name", "turtle-sim-test-ros", "-v", f"{tree}:/src:ro",
            "turtle-sim:test-ros", "/src/docker/ros-tests.sh",
        ],
    ]  # fmt: skip
    assert r.stderr.splitlines() == ["run-tests.sh: ros", "run-tests.sh: ros passed"]


def test_ros_takes_the_names_and_the_workspace_volume_it_is_given(tmp_path):
    r, tree, calls = run_tests(
        tmp_path, "ros", TURTLE_TEST_IMAGE="mine:x", TURTLE_TEST_NAME="mine", TURTLE_TEST_WS="ws"
    )
    assert r.returncode == 0, r.stderr
    assert calls == [
        ["build", "-q", "-t", "mine:x-ros", "-f", "docker/ros.Dockerfile", "."],
        [
            "run", "--rm", "--name", "mine-ros", "-v", f"{tree}:/src:ro", "-v", "ws:/ws",
            "mine:x-ros", "/src/docker/ros-tests.sh",
        ],
    ]  # fmt: skip


def test_an_unknown_mode_is_refused_before_anything_runs(tmp_path):
    r, _, calls = run_tests(tmp_path, "rose")
    assert r.returncode == 2
    assert calls == []
    assert "unknown mode 'rose'" in r.stderr


# --- docker/ros-tests.sh --------------------------------------------------------

# The three paths of the container, each as it stands in the script.
CONTAINER_PATHS = {
    "SRC=/src\n": "SRC={src}\n",
    "WS=/ws\n": "WS={ws}\n",
    'source "/opt/ros/$ROS_DISTRO/setup.bash"': 'source "{ros}/$ROS_DISTRO/setup.bash"',
}


def ros_tests(tmp_path: Path, *args: str, **env: str):
    """ros-tests.sh from a copy whose container paths point under tmp_path;
    returns the process, the workspace and the stand-ins' records."""
    src, ws, ros = tmp_path / "src", tmp_path / "ws", tmp_path / "opt-ros"
    for part in ("ros", "maps", "fleetless"):
        shutil.copytree(ROOT / part, src / part)
    (ros / "jazzy").mkdir(parents=True)
    (ros / "jazzy" / "setup.bash").write_text("")
    script = (ROOT / "docker" / "ros-tests.sh").read_text()
    for path, replacement in CONTAINER_PATHS.items():
        assert script.count(path) == 1, path
        script = script.replace(path, replacement.format(src=src, ws=ws, ros=ros))
    copy = tmp_path / "ros-tests.sh"
    copy.write_text(script)
    bin_dir, log = tmp_path / "bin", tmp_path / "colcon.log"
    stand_in(bin_dir, "colcon", STAND_IN_COLCON)
    r = subprocess.run(
        ["bash", str(copy), *args],
        cwd=tmp_path,
        env=environment(bin_dir, log, ROS_DISTRO="jazzy", **env),
        capture_output=True,
        text=True,
        timeout=60,
    )
    return r, ws, records(log)


BUILD = ["colcon", "build", "--base-paths", "src/turtle-sim/ros", "--event-handlers",
         "console_cohesion+"]  # fmt: skip
TEST = ["colcon", "test", "--base-paths", "src/turtle-sim/ros", "--executor", "sequential",
        "--event-handlers", "console_direct+", "--return-code-on-test-failure"]  # fmt: skip
RESULT = ["colcon", "test-result", "--verbose"]


def test_the_suite_is_one_build_one_sequential_test_and_the_result(tmp_path):
    r, ws, calls = ros_tests(tmp_path)
    assert r.returncode == 0, r.stderr
    assert calls == [
        BUILD,
        TEST,
        [
            "env",
            "ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST",
            f"TURTLE_TEST_ARMED={ws}/armed",
            f"pwd={ws}",
        ],
        RESULT,
    ]
    # The workspace holds a copy of the three parts of the source.
    assert sorted(p.name for p in (ws / "src" / "turtle-sim").iterdir()) == [
        "fleetless",
        "maps",
        "ros",
    ]


def test_a_failed_test_run_is_the_exit_status_and_no_result_is_read(tmp_path):
    r, _, calls = ros_tests(tmp_path, STAND_IN_TEST_STATUS="1")
    assert r.returncode == 1
    assert [c for c in calls if c[0] == "colcon"] == [BUILD, TEST]


@pytest.mark.parametrize("status", ["0", "1"])
def test_a_test_that_did_not_end_is_named_and_fails_the_run(tmp_path, status):
    r, _, calls = ros_tests(tmp_path, STAND_IN_TEST_STATUS=status, STAND_IN_ARMED="pkg_a")
    assert r.returncode == 1
    assert "a test of pkg_a did not end, test_a.py::test_b." in r.stderr
    assert [c for c in calls if c[0] == "colcon"] == [BUILD, TEST]


# --- run-tests.sh ros --shard and --collect-only --------------------------------

RUN = ["run", "--rm", "--name", "turtle-sim-test-ros"]


def ros_tree(tmp_path: Path, files: dict[str, str], weights: str | None) -> Path:
    """A tree of run-tests.sh, empty test files and a weights file: `files`
    maps a package to "cmake" or "python" and its test files, space apart."""
    tree = tmp_path / "tree"
    for package, spec in files.items():
        kind, *tests = spec.split()
        base = tree / "ros" / package
        base.mkdir(parents=True)
        (base / "package.xml").write_text("")
        if kind == "cmake":
            (base / "CMakeLists.txt").write_text("")
        for test in tests:
            (base / test).parent.mkdir(parents=True, exist_ok=True)
            (base / test).write_text("")
    if weights is not None:
        (tree / "tools").mkdir()
        (tree / "tools" / "ros-test-weights.txt").write_text(weights)
    return tree


def run_tree(tmp_path: Path, tree: Path, *args: str, **env: str):
    """run-tests.sh in a tree made by ros_tree; returns the process and the
    `docker` calls after `docker info`."""
    shutil.copy2(ROOT / "run-tests.sh", tree / "run-tests.sh")
    bin_dir, log = tmp_path / "bin", tmp_path / "docker.log"
    stand_in(bin_dir, "docker", STAND_IN_DOCKER)
    log.unlink(missing_ok=True)  # this run's calls, not every run's so far
    r = subprocess.run(
        ["bash", str(tree / "run-tests.sh"), *args],
        cwd=tree,
        env=environment(bin_dir, log, **env),
        capture_output=True,
        text=True,
        timeout=60,
    )
    return r, [c[1:] for c in records(log)[1:]]


def handed(calls: list[list[str]]) -> list[str]:
    """What the one `docker run` hands ros-tests.sh after its name."""
    runs = [c for c in calls if c[:4] == RUN]
    assert len(runs) == 1, calls
    at = runs[0].index("/src/docker/ros-tests.sh")
    return runs[0][at + 1 :]


SMALL = {
    "pkg_msgs": "cmake test/test_interfaces.py test/test_more.py",
    "pkg_sim": "python test/test_heavy.py test/test_light.py test/core/test_core.py",
    "pkg_view": "python test/test_view.py fleetless_view/test_inside.py web/.hidden/test_no.py",
}
SMALL_WEIGHTS = """# a comment, and a line for a file that is gone
100 ros/pkg_sim/test/test_heavy.py
10 ros/pkg_sim/test/test_light.py
30 ros/pkg_view/test/test_view.py
2 ros/pkg_msgs/test/test_interfaces.py
3 ros/pkg_msgs/test/test_more.py
0 ros/pkg_sim/test/core/test_core.py
7 ros/pkg_gone/test/test_gone.py
"""


def test_the_parts_are_cut_heaviest_first_into_the_lightest_part(tmp_path):
    tree = ros_tree(tmp_path, SMALL, SMALL_WEIGHTS)
    parts = []
    for i in (1, 2, 3):
        r, calls = run_tree(tmp_path, tree, "ros", "--shard", f"{i}/3")
        assert r.returncode == 0, r.stderr
        parts.append(handed(calls))
    # 100, 30, then the unnamed file at the mean of the named (153 / 7, the
    # 0 counting as 1, rounded: 22), 10, msgs whole (2 + 3), and that 1.
    assert parts == [
        ["ros/pkg_sim/test/test_heavy.py"],
        ["ros/pkg_view/test/test_view.py", "ros/pkg_msgs"],
        ["ros/pkg_view/fleetless_view/test_inside.py", "ros/pkg_sim/test/test_light.py",
         "ros/pkg_sim/test/core/test_core.py"],
    ]  # fmt: skip


def test_a_part_says_what_it_runs_and_builds_the_image_as_the_suite_does(tmp_path):
    tree = ros_tree(tmp_path, SMALL, SMALL_WEIGHTS)
    r, calls = run_tree(tmp_path, tree, "ros", "--shard=1/3")
    assert r.returncode == 0, r.stderr
    assert calls == [
        ["build", "-q", "-t", "turtle-sim:test-ros", "-f", "docker/ros.Dockerfile", "."],
        [
            *RUN, "-v", f"{tree}:/src:ro", "turtle-sim:test-ros", "/src/docker/ros-tests.sh",
            "ros/pkg_sim/test/test_heavy.py",
        ],
    ]  # fmt: skip
    assert "run-tests.sh: ros part 1/3, about 100s by tools/ros-test-weights.txt:" in r.stderr
    assert "run-tests.sh:   ros/pkg_sim/test/test_heavy.py" in r.stderr


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5, 6])
def test_every_test_file_runs_in_exactly_one_part_on_the_real_tree(tmp_path, count):
    # The repository's own packages and weights; a CMake package is whole.
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "ros").symlink_to(ROOT / "ros")
    (tree / "tools").symlink_to(ROOT / "tools")
    found = []
    for i in range(1, count + 1):
        r, calls = run_tree(tmp_path, tree, "ros", "--shard", f"{i}/{count}")
        assert r.returncode == 0, r.stderr
        found += handed(calls)
    wanted = []
    for package in sorted((ROOT / "ros").iterdir()):
        files = sorted(
            str(p.relative_to(ROOT))
            for p in package.rglob("*.py")
            if p.name.startswith("test_") or p.name.endswith("_test.py")
        )
        if not files:
            continue
        whole = (package / "CMakeLists.txt").exists()
        wanted += [str(package.relative_to(ROOT))] if whole else files
    assert sorted(found) == sorted(wanted)
    assert len(found) == len(set(found))
    assert "ros/fleetless_turtle_msgs" in found


def test_a_file_the_weights_do_not_name_still_runs_once_and_no_weights_at_all_too(tmp_path):
    tree = ros_tree(tmp_path, SMALL, None)
    found = []
    for i in (1, 2):
        r, calls = run_tree(tmp_path, tree, "ros", "--shard", f"{i}/2")
        assert r.returncode == 0, r.stderr
        found += handed(calls)
    assert sorted(found) == [
        "ros/pkg_msgs",
        "ros/pkg_sim/test/core/test_core.py",
        "ros/pkg_sim/test/test_heavy.py",
        "ros/pkg_sim/test/test_light.py",
        "ros/pkg_view/fleetless_view/test_inside.py",
        "ros/pkg_view/test/test_view.py",
    ]


def test_collect_only_is_handed_on_first_with_or_without_a_part(tmp_path):
    tree = ros_tree(tmp_path, SMALL, SMALL_WEIGHTS)
    r, calls = run_tree(tmp_path, tree, "ros", "--collect-only")
    assert r.returncode == 0, r.stderr
    assert handed(calls) == ["--collect-only"]
    r, calls = run_tree(tmp_path, tree, "ros", "--shard", "1/3", "--collect-only")
    assert r.returncode == 0, r.stderr
    assert handed(calls) == ["--collect-only", "ros/pkg_sim/test/test_heavy.py"]
    assert r.stdout == ""


@pytest.mark.parametrize(
    "shard", ["0/3", "4/3", "1/0", "01/3", "a/3", "1/", "/3", "3", "1/100", "1/3/3", ""]
)
def test_a_shard_that_is_no_part_is_refused_before_anything_is_built(tmp_path, shard):
    tree = ros_tree(tmp_path, SMALL, SMALL_WEIGHTS)
    r, calls = run_tree(tmp_path, tree, "ros", "--shard", shard)
    assert r.returncode == 2
    assert calls == []
    assert f"--shard wants <i>/<N>, 1 <= i <= N <= 99, e.g. 2/3; got '{shard}'." in r.stderr


def test_a_shard_without_its_value_is_refused(tmp_path):
    r, calls = run_tree(tmp_path, ros_tree(tmp_path, SMALL, SMALL_WEIGHTS), "ros", "--shard")
    assert r.returncode == 2
    assert calls == []


def test_more_parts_than_test_files_is_refused(tmp_path):
    tree = ros_tree(tmp_path, SMALL, SMALL_WEIGHTS)
    r, calls = run_tree(tmp_path, tree, "ros", "--shard", "7/7")
    assert r.returncode == 2
    assert calls == []
    assert "ros part 7/7 has nothing to run" in r.stderr


def test_ros_refuses_what_is_none_of_its_options(tmp_path):
    tree = ros_tree(tmp_path, SMALL, SMALL_WEIGHTS)
    r, calls = run_tree(tmp_path, tree, "ros", "--shards", "1/3")
    assert r.returncode == 2
    assert calls == []
    assert "ros takes --shard <i>/<N> and --collect-only, not '--shards'." in r.stderr


@pytest.mark.parametrize("mode", ["lint", "unit", "yaml", "image", "all"])
@pytest.mark.parametrize("option", ["--shard", "--shard=1/3", "--collect-only"])
def test_another_mode_refuses_the_options_of_ros(tmp_path, mode, option):
    r, calls = run_tree(tmp_path, ros_tree(tmp_path, SMALL, SMALL_WEIGHTS), mode, option, "1/3")
    assert r.returncode == 2
    assert calls == []
    assert f"run-tests.sh: {option.split('=')[0]} is an option of ros, not of {mode}." in r.stderr


def test_another_mode_still_ignores_what_follows_it(tmp_path):
    r, calls = run_tree(tmp_path, ros_tree(tmp_path, SMALL, SMALL_WEIGHTS), "lint", "whatever")
    assert r.returncode == 0, r.stderr
    assert r.stderr.splitlines() == ["run-tests.sh: lint", "run-tests.sh: lint passed"]


# --- ros-tests.sh with parts ----------------------------------------------------

PACKAGES = "fleetless_turtle_msgs fleetless_turtle_sim fleetless_turtle_viewer"
SIM = "ros/fleetless_turtle_sim/test"


def colcon_calls(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if c[0] == "colcon"]


def test_a_part_runs_its_packages_in_colcon_s_order_each_with_only_its_files(tmp_path):
    r, _, calls = ros_tests(
        tmp_path,
        "ros/fleetless_turtle_viewer/test/test_viewer_stop.py",
        f"{SIM}/test_simulator_stop.py",
        "ros/fleetless_turtle_msgs",
        f"{SIM}/core/test_world.py",
        STAND_IN_PACKAGES=PACKAGES,
    )
    assert r.returncode == 0, r.stderr
    one = TEST[:4] + ["--packages-select"]
    rest = TEST[4:]
    assert colcon_calls(calls) == [
        BUILD,
        ["colcon", "list", "--base-paths", "src/turtle-sim/ros", "--topological-order",
         "--names-only"],
        [*one, "fleetless_turtle_msgs", *rest],
        [*one, "fleetless_turtle_sim", *rest, "--pytest-args", "test/test_simulator_stop.py",
         "test/core/test_world.py"],
        [*one, "fleetless_turtle_viewer", *rest, "--pytest-args", "test/test_viewer_stop.py"],
        RESULT,
    ]  # fmt: skip


def test_a_failed_package_of_a_part_does_not_stop_the_next_and_fails_the_run(tmp_path):
    r, _, calls = ros_tests(
        tmp_path,
        f"{SIM}/test_simulator_stop.py",
        "ros/fleetless_turtle_viewer/test/test_viewer_stop.py",
        STAND_IN_PACKAGES=PACKAGES,
        STAND_IN_FAILING="fleetless_turtle_sim",
    )
    assert r.returncode == 1
    selected = [c[c.index("--packages-select") + 1] for c in colcon_calls(calls) if c[1] == "test"]
    assert selected == ["fleetless_turtle_sim", "fleetless_turtle_viewer"]
    assert RESULT not in calls


def test_a_part_drops_what_a_kept_workspace_holds_from_other_runs(tmp_path):
    stale = tmp_path / "ws" / "build" / "fleetless_turtle_cameras"
    (stale / "test_results").mkdir(parents=True)
    (stale / "pytest.xml").write_text("")
    r, _, _ = ros_tests(tmp_path, f"{SIM}/test_simulator_stop.py", STAND_IN_PACKAGES=PACKAGES)
    assert r.returncode == 0, r.stderr
    assert not (stale / "test_results").exists()
    assert not (stale / "pytest.xml").exists()


@pytest.mark.parametrize(
    "part", ["ros/fleetless_turtle_cameras/test/test_cameras_stop.py", f"{SIM}/test_none.py"]
)
def test_a_part_that_is_not_in_the_workspace_is_refused_before_a_test_runs(tmp_path, part):
    # The first is a real file of a package colcon did not list.
    r, _, calls = ros_tests(tmp_path, part, STAND_IN_PACKAGES=PACKAGES)
    assert r.returncode == 2
    assert f"'{part}' is no test file or package of this workspace." in r.stderr
    assert [c[1] for c in colcon_calls(calls)] == ["build", "list"]


# Asked to collect, it answers as pytest's `-q --collect-only` does: an id
# per file it is given (a whole package: one of its own), a blank line, a
# summary.
STAND_IN_PYTHON = """#!/bin/sh
{ echo '>>> python3'; echo "pwd=$PWD"; for a in "$@"; do printf '%s\\n' "$a"; done; } \\
    >> "$STAND_IN_LOG"
given=
for a in "$@"; do
    case "$a" in *.py) echo "$a::test_one"; given=1 ;; esac
done
[ -n "$given" ] || echo "test/test_whole.py::test_one"
printf '\\n3 tests collected in 0.01s\\n'
"""


def test_collect_only_prints_every_package_s_ids_and_runs_no_test(tmp_path):
    stand_in(tmp_path / "bin", "python3", STAND_IN_PYTHON)
    r, ws, calls = ros_tests(tmp_path, "--collect-only", STAND_IN_PACKAGES=PACKAGES)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == [
        f"ros/{p}/test/test_whole.py::test_one" for p in PACKAGES.split()
    ]
    assert "colcon build says this" in r.stderr
    assert [c[1] for c in colcon_calls(calls)] == ["build", "list"]
    pythons = [c for c in calls if c[0] == "python3"]
    assert pythons[0] == [
        "python3", f"pwd={ws}/src/turtle-sim/ros/fleetless_turtle_msgs",
        "-m", "pytest", "-q", "--collect-only", "-p", "no:cacheprovider",
    ]  # fmt: skip


def test_collect_only_with_parts_prints_the_part_s_ids(tmp_path):
    stand_in(tmp_path / "bin", "python3", STAND_IN_PYTHON)
    r, _, calls = ros_tests(
        tmp_path,
        "--collect-only",
        f"{SIM}/test_simulator_stop.py",
        "ros/fleetless_turtle_msgs",
        STAND_IN_PACKAGES=PACKAGES,
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == [
        "ros/fleetless_turtle_msgs/test/test_whole.py::test_one",
        f"{SIM}/test_simulator_stop.py::test_one",
    ]
    assert [c[1] for c in colcon_calls(calls)] == ["build", "list"]
