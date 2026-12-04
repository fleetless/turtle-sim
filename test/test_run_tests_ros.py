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
# the setup file the script sources next, a test may leave a test's note
# (STAND_IN_ARMED) and may fail (STAND_IN_TEST_STATUS).
STAND_IN_COLCON = """#!/bin/sh
{ echo '>>> colcon'; for a in "$@"; do printf '%s\\n' "$a"; done; } >> "$STAND_IN_LOG"
case "$1" in
    build) mkdir -p install && : > install/setup.bash ;;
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
