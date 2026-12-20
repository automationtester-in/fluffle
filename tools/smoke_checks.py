"""Exercise configured offline scanners on synthetic data only, without a CodeRabbit call."""

import subprocess
import sys
import tempfile
from pathlib import Path

from fluffle import policy
from fluffle.state import State


def exercise(root: Path, plan: policy.Policy, defect: bool) -> bool:
    repo = root / "fixture"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", "--template=", str(repo)], check=True)
    workflow = repo / ".github/workflows/demo.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "name: tests\non: push\npermissions: "
        + ("write-all" if defect else "{}")
        + "\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
        + ("      - uses: actions/checkout@v4\n" if defect else "")
    )
    (repo / "app.py").write_text(
        'import os\nimport subprocess\nsubprocess.run("echo ok", shell=True)\n' if defect else "print(123)\n"
    )
    (repo / "run.sh").write_text("#!/bin/sh\necho " + ("$value" if defect else "ok") + "\n")
    (repo / "fixture.md").write_text('api_key = "' + "gh" + "p_" + "abc123DEF456" * 3 + '"\n' if defect else "example")
    (repo / "requirements.txt").write_text("requests==" + ("2.19.0" if defect else "2.34.2") + "\n")
    subprocess.run(["git", "-C", str(repo), "add", "--force", "."], check=True)
    checks = policy.CheckSet().run(plan, State(root / "state"), repo, None, False)
    expected = "findings" if defect else "clean"
    for name, row in checks.items():
        print(expected, name, row["status"], row.get("count"), row.get("duration_seconds"), flush=True)
    return all(row["status"] == expected for row in checks.values())


if __name__ == "__main__":
    selected = policy.load(State(Path(sys.argv[1])))
    if not selected or not selected.images or policy.PATCH_REVIEWERS.intersection(selected.images):
        sys.exit("Supply a state directory with a static scanner policy only.")
    passed = True
    for bad in (True, False):
        with tempfile.TemporaryDirectory() as directory:
            passed &= exercise(Path(directory), selected, bad)
    sys.exit(0 if passed else 1)
