import shutil
import os
import sys
import unittest
from unittest import mock
from ggufbench import executors

# executors._typescript runs `bun` and _java runs `javac`; skip on machines
# without the toolchain (CI installs bun; ubuntu-latest ships Temurin JDK).
HAS_BUN = shutil.which("bun") is not None
HAS_JAVAC = shutil.which("javac") is not None
HAS_UNSHARE = shutil.which("unshare") is not None


HAS_SANDBOX = executors._probe_sandbox()

PY_TEST_PASS = "from solution import *\nassert add(2,3)==5\nprint('OK')\n"
PY_TEST_FAIL = "from solution import *\nassert add(2,3)==6\n"
PY_SOL = "def add(a,b):\n    return a+b\n"
PY_SOL_BAD = "def add(a,b):\n    return a-b\n"

@unittest.skipUnless(HAS_SANDBOX, "host cannot create isolated namespaces (unshare -Urn); code-execution coverage runs on sandboxed hosts")
class TestPyExecutor(unittest.TestCase):
    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    def test_pass(self):
        r = executors.run("python", PY_SOL, PY_TEST_PASS)
        self.assertTrue(r["passed"])
        self.assertIn("OK", r["output"])
    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    def test_fail(self):
        r = executors.run("python", PY_SOL_BAD, PY_TEST_FAIL)
        self.assertFalse(r["passed"])
        self.assertIn("AssertionError", r["output"])
    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    def test_no_solution_code(self):
        r = executors.run("python", None, PY_TEST_PASS)
        self.assertFalse(r["passed"])
    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    def test_bash_pass(self):
        sol = 'add() { echo $(($1+$2)); }\n'
        tst = 'source solution.sh\n[ "$(add 2 3)" = "5" ] || { echo FAIL; exit 1; }\necho OK\n'
        r = executors.run("bash", sol, tst)
        self.assertTrue(r["passed"])
    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    def test_bash_fail(self):
        sol = 'add() { echo $(($1-$2)); }\n'
        tst = 'source solution.sh\n[ "$(add 2 3)" = "5" ] || exit 1\n'
        r = executors.run("bash", sol, tst)
        self.assertFalse(r["passed"])
    @unittest.skipUnless(HAS_JAVAC, "javac not installed")
    def test_java_pass(self):
        sol = 'public class Solution { public static int add(int a,int b){ return a+b; } }\n'
        tst = ('public class Test { public static void main(String[] a){\n'
               ' if (Solution.add(2,3)!=5) throw new RuntimeException("FAIL");\n'
               ' System.out.println("OK"); } }\n')
        r = executors.run("java", sol, tst)
        self.assertTrue(r["passed"], r["output"])
    @unittest.skipUnless(HAS_JAVAC, "javac not installed")
    def test_java_fail(self):
        sol = 'public class Solution { public static int add(int a,int b){ return a-b; } }\n'
        tst = ('public class Test { public static void main(String[] a){\n'
               ' if (Solution.add(2,3)!=5) throw new RuntimeException("FAIL"); } }\n')
        r = executors.run("java", sol, tst)
        self.assertFalse(r["passed"])
    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    @unittest.skipUnless(HAS_BUN, "bun not installed")
    def test_typescript_pass(self):
        sol = 'export function add(a:number,b:number):number { return a+b; }\n'
        tst = 'import { add } from "./solution";\nif (add(2,3)!==5) throw new Error("FAIL");\nconsole.log("OK");\n'
        r = executors.run("typescript", sol, tst)
        self.assertTrue(r["passed"], r["output"])


@unittest.skipUnless(HAS_SANDBOX, "host cannot create isolated namespaces (unshare -Urn); code-execution coverage runs on sandboxed hosts")
class TestExtraFiles(unittest.TestCase):
    """R2/R3 discriminative_tasks: els fitxers de suport existeixen al sandbox."""

    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    def test_python_sees_fixture(self):
        sol = "def first():\n    return open('data.csv').read().strip()\n"
        tst = "from solution import *\nassert first() == 'alpha\\nbeta'\nprint('OK')\n"
        r = executors.run("python", sol, tst, extra_files={"data.csv": "alpha\nbeta\n"})
        self.assertTrue(r["passed"], r["output"])

    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    def test_bash_sees_fixture(self):
        sol = 'first() { head -n 1 fixture.txt; }\n'
        tst = 'source solution.sh\n[ "$(first)" = "alpha" ] || exit 1\necho OK\n'
        r = executors.run("bash", sol, tst, extra_files={"fixture.txt": "alpha\nbeta\n"})
        self.assertTrue(r["passed"], r["output"])

    @unittest.skipUnless(HAS_JAVAC, "javac not installed")
    def test_java_helper_class_compiled(self):
        # R3: EXTRA_FILES pot ser una classe de suport compilada amb solution+test
        sol = ('public class Solution { public static int twice(int x){ return Helper.dbl(x); } }\n')
        helper = 'public class Helper { public static int dbl(int x){ return 2*x; } }\n'
        tst = ('public class Test { public static void main(String[] a){\n'
               ' if (Solution.twice(21)!=42) throw new RuntimeException("FAIL");\n'
               ' System.out.println("OK"); } }\n')
        r = executors.run("java", sol, tst, extra_files={"Helper.java": helper})
        self.assertTrue(r["passed"], r["output"])

    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    @unittest.skipUnless(HAS_BUN, "bun not installed")
    def test_typescript_imports_extra_module(self):
        sol = ('import { twice } from "./helper";\n'
               'export function quad(x: number): number { return twice(twice(x)); }\n')
        helper = "export function twice(n: number): number { return n * 2; }\n"
        tst = ('import { quad } from "./solution";\n'
               'if (quad(3) !== 12) throw new Error("FAIL");\nconsole.log("OK");\n')
        r = executors.run("typescript", sol, tst, extra_files={"helper.ts": helper})
        self.assertTrue(r["passed"], r["output"])

    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    def test_runner_files_win_on_collision(self):
        # Els noms reservats (solution/test) es escriuen DESPRÉS: l'extra no els pot capturar
        sol = "def ok():\n    return 1\n"
        tst = "from solution import *\nassert ok() == 1\nprint('OK')\n"
        r = executors.run("python", sol, tst, extra_files={"solution.py": "BAD"})
        self.assertTrue(r["passed"], r["output"])

    @unittest.skipUnless(HAS_UNSHARE, "unshare not available")
    def test_missing_extra_file_fails(self):
        sol = "def first():\n    return open('data.csv').read().strip()\n"
        tst = "from solution import *\nassert first() == 'alpha'\n"
        r = executors.run("python", sol, tst)  # sense extra_files: no hi ha fixture
        self.assertFalse(r["passed"])


class TestSandbox(unittest.TestCase):
    """Unit tests for sandbox availability logic — mocked, no kernel deps.

    Every mutation of the cached `executors.SANDBOX_AVAILABLE` goes through
    `mock.patch.object` (each test enters its own patch): the value is restored to
    whatever the host had, so a leaked `None` can never silently defeat the fail-closed
    gate for the tests that run later (the CI incident of 2026-10-16: three graders tests
    hit the raise while others slipped through in degraded mode)."""

    def _sandbox(self, value):
        """Pin the cached probe answer for the duration of the test."""
        return self.enterContext(mock.patch.object(executors, "SANDBOX_AVAILABLE", value))

    @mock.patch.dict(os.environ, {}, clear=True)
    def test_unavailable_no_override_raises(self):
        self._sandbox(False)
        with self.assertRaises(RuntimeError) as ctx:
            executors.run("python", PY_SOL, PY_TEST_PASS)
        self.assertIn("Network isolation unavailable", str(ctx.exception))

    @mock.patch.dict(os.environ, {"GGUFBENCH_ALLOW_NO_SANDBOX": "1"})
    def test_unavailable_with_override_runs_degraded(self):
        self._sandbox(False)
        r = executors.run("python", PY_SOL, PY_TEST_PASS)
        self.assertTrue(r["passed"])
        self.assertEqual(r.get("sandbox"), "none")

    def test_prefix_skips_timeout_binary_when_missing(self):
        # macOS dev hosts ship no GNU timeout: the prefix degrades to the
        # sandbox part only and _safe_run's subprocess clock keeps guarding
        # (regression: FileNotFoundError crashed every degraded run there).
        with mock.patch.object(executors.shutil, "which", return_value=None):
            self._sandbox(False)
            self.assertEqual(executors._sandbox_prefix(5), [])
            self._sandbox(True)
            self.assertEqual(executors._sandbox_prefix(5), ["unshare", "-Urn"])

    def test_prefix_keeps_timeout_binary_when_present(self):
        # The normal Linux bench host: timeout stays first in the prefix.
        with mock.patch.object(executors.shutil, "which",
                               side_effect=lambda name: f"/usr/bin/{name}"):
            self._sandbox(False)
            self.assertEqual(executors._sandbox_prefix(5), ["timeout", "5"])
            self._sandbox(True)
            self.assertEqual(executors._sandbox_prefix(5),
                             ["timeout", "5", "unshare", "-Urn"])

    @mock.patch.object(executors, '_probe_sandbox', return_value=True)
    @mock.patch('subprocess.run')
    def test_available_returns_unshare(self, mock_run, mock_probe):
        # Mock subprocess.run so unshare -n doesn't actually fail on this host.
        mock_run.return_value = unittest.mock.MagicMock(returncode=0)
        self._sandbox(True)
        r = executors.run("python", PY_SOL, PY_TEST_PASS)
        self.assertTrue(r["passed"])
        self.assertEqual(r.get("sandbox"), "unshare")


if __name__ == "__main__":
    unittest.main()