"""PDF와 분석 파일은 Drive, 열려 있는 SQLite는 Colab의 임시 디스크에서 처리합니다."""

import shutil, sqlite3, tempfile, hashlib, time
from contextlib import closing
from pathlib import Path
from notice_registry import NoticeRegistry


def digest(path):
    if not path.exists():
        return None
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class DriveStorage:
    def __init__(self, project, scratch):
        project = Path(project)
        if not project.is_dir():
            raise RuntimeError("개인 Drive를 먼저 연결하세요.")
        self.project = project
        self.root = project / "run_output"
        self.root.mkdir(exist_ok=True)
        self.saved = self.root / "notice_registry.sqlite3"
        self.temp = tempfile.TemporaryDirectory(dir=scratch, prefix="zpt-")
        self.db = Path(self.temp.name) / self.saved.name
        self.baseline = digest(self.saved)
        if self.baseline:
            shutil.copyfile(self.saved, self.db)
            if digest(self.db) != self.baseline or self.db.stat().st_size < 100:
                raise RuntimeError("Drive DB 사본 확인 실패")
            with closing(sqlite3.connect(self.db)) as db:
                if (
                    db.execute("pragma quick_check").fetchone()[0] != "ok"
                    or not db.execute("SELECT 1 FROM sqlite_master WHERE name='api_run'").fetchone()
                ):
                    raise RuntimeError("복원할 DB의 형식을 확인하세요.")
        self.registry = NoticeRegistry(self.db)
        self.last = time.monotonic()

    def backup(self):
        if not self.project.is_dir() or not self.root.is_dir():
            raise RuntimeError("Drive 연결을 확인하세요.")
        local = self.db.with_suffix(".snapshot")
        self.registry.backup_to(local)
        with tempfile.NamedTemporaryFile(dir=self.root, prefix=".snapshot-", delete=False) as f:
            pending = Path(f.name)
        try:
            shutil.copyfile(local, pending)
            checksum = digest(local)
            if checksum != digest(pending):
                raise RuntimeError("Drive 전송 검사 실패")
            if digest(self.saved) != self.baseline:
                raise RuntimeError("다른 세션이 Drive DB를 변경해 저장을 중단했습니다.")
            if self.baseline:
                prev = pending.with_suffix(".previous")
                shutil.copyfile(self.saved, prev)
                prev.replace(self.saved.with_suffix(".previous.sqlite3"))
            pending.replace(self.saved)
            self.baseline = checksum
            self.last = time.monotonic()
        finally:
            pending.unlink(missing_ok=True)
            local.unlink(missing_ok=True)
