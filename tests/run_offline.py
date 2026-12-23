"""개인 키를 사용하지 않는 기본 회귀 검사. 외부 SDK·실환경 검사는 별도로 분리한다."""
import os
import socket
import sys
import unittest
from pathlib import Path


def deny_network(event, args):
    # 현재 검사 프로세스에서 외부 TCP 연결을 차단한다.
    if event == "socket.connect" and args[0].family in (socket.AF_INET, socket.AF_INET6):
        raise OSError("오프라인 검사에서는 네트워크 연결을 허용하지 않습니다.")


def main():
    os.environ["JIPPT_TEST"] = "1"
    sys.addaudithook(deny_network)
    loader = unittest.TestLoader()
    cases = unittest.TestSuite()
    root = Path(__file__).resolve().parent
    for path in sorted(root.glob("test_*.py")):
        if path.stem != "test_runtime_integration":
            cases.addTests(loader.loadTestsFromName(path.stem))
    for name in ("test_dashboard_first_open_filter_answer_and_restore",):
        cases.addTests(loader.loadTestsFromName("test_runtime_integration.RealLibraries."+name))
    return 0 if unittest.TextTestRunner(verbosity=2).run(cases).wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
