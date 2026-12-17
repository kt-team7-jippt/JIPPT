"""Google Drive 데스크톱 동기화 폴더를 사용합니다. 원본 자료는 이동하거나 삭제하지 않습니다."""

from pathlib import Path
import hashlib
import os
import sqlite3
import shutil
import string
import tempfile
from contextlib import closing

DB = "notice_registry.sqlite3"


def drive_root(explicit=None):
    selected = explicit
    if selected:
        root = Path(selected).expanduser().resolve()
        if not root.is_dir():
            raise RuntimeError(
                f"내 드라이브 폴더에 접근할 수 없습니다. Google Drive 연결을 확인하세요. {root}"
            )
        return root
    parents = list((Path.home() / "Library/CloudStorage").glob("GoogleDrive-*"))
    if os.name == "nt":
        parents.extend(Path(f"{letter}:/") for letter in string.ascii_uppercase[2:])
    found = {
        p.resolve()
        for parent in parents
        for name in ("My Drive", "내 드라이브", "MyDrive")
        if (p := parent / name).is_dir()
    }
    if len(found) != 1:
        raise RuntimeError(
            '내 드라이브를 하나로 결정할 수 없습니다. Google Drive 데스크톱 앱에 로그인한 후 --drive-root "내 드라이브 실제 경로"를 지정하세요.'
        )
    return found.pop()


def setup_data(root, source=None):
    project = root / "PublicRentalRAG"
    dest = project / "run_output"
    project.mkdir(exist_ok=True)
    if source is None:
        dest.mkdir(exist_ok=True)
        return dest
    source = Path(source).expanduser().resolve()
    if not (source / DB).is_file() or source == dest or source in dest.parents:
        raise RuntimeError("기존 run_output 폴더와 SQLite 파일을 확인하세요.")
    if dest.exists() and any(dest.iterdir()):
        raise RuntimeError(
            "Drive의 run_output에 자료가 있어 복사를 중단합니다. 기존 자료를 덮어쓰지 않습니다."
        )
    if any(p.is_symlink() for p in source.rglob("*")):
        raise RuntimeError("원본에 심볼릭 링크가 있어 복사를 중단합니다.")
    # SQLite backup produces a consistent snapshot, including committed WAL data.
    with tempfile.TemporaryDirectory(dir=project, prefix=".import-") as tmp:
        stage = Path(tmp) / "run_output"
        shutil.copytree(
            source, stage, ignore=shutil.ignore_patterns(DB, DB + "-*", ".notice_pipeline.lock")
        )
        missing = 0
        with closing(
            sqlite3.connect((source / DB).as_uri() + "?mode=ro", uri=True)
        ) as src, closing(sqlite3.connect(stage / DB)) as db:
            src.backup(db)
            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise RuntimeError("SQLite 검증 실패")
            for (digest,) in db.execute("SELECT sha256 FROM document").fetchall():
                if len(digest) != 64 or any(c not in string.hexdigits for c in digest):
                    raise RuntimeError("PDF 해시 형식 오류")
                candidates = (stage / "pdfs" / digest[:2]).glob(digest[:16] + "*.pdf")
                match = next(
                    (p for p in candidates if hashlib.sha256(p.read_bytes()).hexdigest() == digest),
                    None,
                )
                if match:
                    db.execute(
                        "UPDATE document SET file_path=? WHERE sha256=?",
                        (str(dest / match.relative_to(stage)), digest),
                    )
                else:
                    missing += 1
            db.commit()
        if dest.exists():
            dest.rmdir()  # succeeds only for an empty target
        stage.rename(dest)
    print(f"기록 복사 완료 · 원본 PDF를 확인하지 못한 DB 항목 {missing}개 · 원본 보존")
    return dest
