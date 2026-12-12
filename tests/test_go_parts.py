"""Leaving out one part of a Go solution."""

import re
import shutil
from pathlib import Path

import pytest

from taskvet import golang
from taskvet.checks import _GO_BUILD_FAILED
from taskvet.mutate import Source, control, mutants_of
from taskvet.parts import describe, parts_of

from test_harbor import load_task, needs_docker


def _plain(lines):
    """Details without the [id] used to mark a warning as checked."""
    return [re.sub(r"  \[[0-9a-f]{8}\]$", "", line) for line in lines]


BEFORE = """package shop

import "strings"

// Shipping is the cost of sending an order.
func Shipping(total int, member bool) int {
	return 5
}

func Label(name string) string {
	return name
}
"""

AFTER = """package shop

import (
	"strings"
)

// Shipping is the cost of sending an order; members pay half.
func Shipping(total int, member bool) int {
	if total > 100 {
		return 0
	}
	if member {
		return 2
	}
	return 5
}

func Label(name string) string {
	return strings.TrimSpace(name)
}
"""


def parts(before, after, path="shop/shop.go"):
    return parts_of([Source(path, before, after)], 100)


@pytest.fixture(params=["gofmt", "no gofmt"])
def toolchain(request, monkeypatch):
    if request.param == "gofmt" and not shutil.which("gofmt"):
        pytest.skip("gofmt isn't installed")
    if request.param == "no gofmt":
        monkeypatch.setattr(shutil, "which", lambda name: None)


def test_each_part_of_a_go_file_is_left_out_on_its_own(toolchain):
    found = parts(BEFORE, AFTER)
    assert [p.line for p in found] == [9, 19]
    shipping, label = found
    assert "if total > 100" not in shipping.source and "return 5" in shipping.source
    assert "strings.TrimSpace" in shipping.source
    assert label.source.endswith("func Label(name string) string {\n\treturn name\n}\n")


def test_comments_and_imports_are_not_parts(toolchain):
    # The import block and the changed comment are left alone: tests shouldn't have to notice them
    assert all("import" not in "".join(p.added) and "//" not in "".join(p.added) for p in parts(BEFORE, AFTER))
    assert parts("package a\n\n// old\nvar X = 1\n", "package a\n\n// new\nvar X = 1\n") == []
    assert parts("package a\n\nvar X = 1\n", "package a\n\nimport \"os\"\n\nvar X = 1\n") == []


def test_go_parts_are_shown_as_a_diff_without_comments(toolchain):
    _, label = parts(BEFORE, AFTER)
    assert describe(label) == [
        "can be left out: shop/shop.go:19",
        "    - return name",
        "    + return strings.TrimSpace(name)",
    ]


def test_blocks_that_need_each_other_are_one_go_part(toolchain):
    before = "package a\n\nfunc F() int {\n\treturn 1\n}\n"
    after = "package a\n\nfunc F() int {\n\tfor {\n\t\tbreak\n\t}\n\treturn 2\n}\n"
    assert len(parts(before, after)) == 1


def test_go_that_does_not_parse_is_skipped(toolchain):
    assert parts("package a\n\nvar X = 1\n", "package a\n\nvar X = (\n") == []
    assert parts("package a\n\nvar X = 1\n", 'package a\n\nvar X = "1\n') == []


def test_no_bugs_are_planted_in_go():
    assert mutants_of([Source("a.go", BEFORE, AFTER)], 100) == []


def test_the_go_control_is_the_solution_unchanged():
    file = Source("a.go", BEFORE, AFTER)
    assert control(file).source == AFTER


def test_strings_and_comments_do_not_hide_code():
    assert golang.essence('package a\n\nvar s = "// not a comment"\n') != golang.essence("package a\n\nvar s = \"\"\n")
    assert golang.essence("package a\n\nvar s = `{`\n") == golang.essence("package a\n\n\nvar s = `{` // why\n")
    assert golang.essence("package a\nvar a = b\nvar c = d\n") != golang.essence("package a\nvar a = b var c = d\n")


@pytest.mark.parametrize(
    "output",
    [
        "FAIL\tgithub.com/labstack/echo/v4 [build failed]",
        "./echo.go:12:2: declared and not used: y",
        './echo.go:5:2: "strings" imported and not used',
    ],
)
def test_go_build_failures_are_recognised(output):
    assert _GO_BUILD_FAILED.search(output)


def test_a_failing_go_test_is_not_a_build_failure():
    assert not _GO_BUILD_FAILED.search("--- FAIL: TestShipping (0.00s)\nFAIL\tgithub.com/x/shop\t0.01s")


GO_EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "harbor-go-unfinished-fix"


@needs_docker
def test_go_parts_are_left_out_in_containers():
    from taskvet.checks import Status, vet

    report = vet(load_task(str(GO_EXAMPLE)), runs=1)
    needed, bugs = report.checks[-2], report.checks[-1]
    assert (needed.status, needed.summary) == (Status.WARN, "the tests fail without 1 of 2 part(s)")
    assert _plain(needed.details[:4]) == ["can be left out: /app/shop.go:12-14", "    + if member {", "    +  price /= 2", "    + }"]
    assert "1 more part(s) don't compile when left out, so they are not counted" in needed.details
    assert bugs.status is Status.SKIP


@needs_docker
def test_tests_the_solution_brings_along_are_not_parts(tmp_path):
    # Tasks mined from fix commits often copy the commit's updated _test.go files in with the fix.
    from taskvet.checks import Status, vet

    task = tmp_path / "task"
    shutil.copytree(GO_EXAMPLE, task)
    more = 'func TestMore(t *testing.T) {\n\tif Label("a") == "" {\n\t\tt.Fatal("empty")\n\t}\n}\n'
    extra = '\nfunc TestExtra(t *testing.T) {\n\tif Label("b") == "" {\n\t\tt.Fatal("empty")\n\t}\n}\n'
    (task / "environment" / "app" / "label_test.go").write_text('package shop\n\nimport "testing"\n\n' + more)
    (task / "solution" / "label_test.go").write_text('package shop\n\nimport "testing"\n\n' + more + extra)
    solve = task / "solution" / "solve.sh"
    solve.write_text(solve.read_text() + "cp /solution/label_test.go /app/\n")
    needed = vet(load_task(str(task)), runs=1).checks[-2]
    assert (needed.status, needed.summary) == (Status.WARN, "the tests fail without 1 of 2 part(s)")
    assert not any("_test.go" in line for line in needed.details)


def test_message_text_that_the_instructions_do_not_mention_is_not_a_part():
    before = 'package a\n\nimport "fmt"\n\nfunc F() error {\n\treturn fmt.Errorf("bad input")\n}\n'
    after = before.replace("bad input", "invalid input")
    assert parts_of([Source("a.go", before, after)], 100, "Fix F.") == []
    assert len(parts_of([Source("a.go", before, after)], 100, 'F should say "invalid input".')) == 1
    assert len(parts_of([Source("a.go", before, after)], 100)) == 1  # without instructions nothing is assumed


def test_only_messages_lose_their_text():
    code = 'package a\nvar x = f("a")\nvar y = fmt.Errorf("b %d", g("c"))\nfunc h() { fmt.Fprintln(os.Stderr, "d"); fmt.Println("e") }\n'
    text = golang.essence(code, "")
    assert '"a"' in text and '"b %d"' not in text and '"c"' in text and '"d"' not in text and '"e"' in text
