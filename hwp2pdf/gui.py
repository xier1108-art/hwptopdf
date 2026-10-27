from __future__ import annotations

import os
import subprocess
from datetime import datetime

from PyQt6.QtCore import QSettings, Qt, QThreadPool
from PyQt6.QtGui import QBrush, QColor, QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .converter import ConversionSetupError, check_setup
from .log import LOG_PATH
from .privacy import merge_pdfs
from .worker import (
    CancelToken,
    ConversionTask,
    ConvertOptions,
    TaskResult,
    close_all_converters,
    unique_pdf_paths,
)

SUPPORTED_EXTS = (".hwp", ".hwpx")

STATUS_WAIT = "대기"
STATUS_RUN = "변환 중"
STATUS_DONE = "완료"
STATUS_FAIL = "실패"
STATUS_CANCEL = "취소됨"

STATUS_COLORS = {
    STATUS_RUN: "#1565c0",
    STATUS_DONE: "#2e7d32",
    STATUS_FAIL: "#c62828",
    STATUS_CANCEL: "#757575",
}


class FileTable(QTableWidget):
    def __init__(self, parent=None):
        super().__init__(0, 3, parent)
        self.setHorizontalHeaderLabels(["파일", "상태", "메시지"])
        header = self.horizontalHeader()
        header.setSectionResizeMode(0, header.ResizeMode.Stretch)
        header.setSectionResizeMode(1, header.ResizeMode.Fixed)
        header.setSectionResizeMode(2, header.ResizeMode.Interactive)
        header.resizeSection(1, 70)
        header.resizeSection(2, 240)
        self.verticalHeader().setVisible(False)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = [url.toLocalFile() for url in event.mimeData().urls()]
        window = self.window()
        if isinstance(window, MainWindow):
            window.add_paths(paths)
        event.acceptProposedAction()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("HWP → PDF 변환기")
        self.resize(780, 660)
        self.setAcceptDrops(True)

        self.settings = QSettings("xier1108-art", "hwptopdf")
        self.files: list[str] = []
        self.pool = QThreadPool.globalInstance()
        self.pending = 0
        self.running = False
        self.cancel_token = CancelToken()
        self.results: list[TaskResult | None] = []

        self._build_ui()
        self._load_settings()

    # ---------- UI 구성 ----------
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        hint = QLabel("변환할 .hwp / .hwpx 파일이나 폴더를 여기로 끌어다 놓으세요.  "
                      "결과를 더블클릭하면 PDF가 열립니다.")
        hint.setStyleSheet("color: gray;")
        layout.addWidget(hint)

        self.table = FileTable()
        self.table.cellDoubleClicked.connect(self._open_row)
        layout.addWidget(self.table)

        btn_row = QHBoxLayout()
        self.add_btn = QPushButton("파일 추가")
        self.add_btn.clicked.connect(self.browse_files)
        self.remove_btn = QPushButton("선택 삭제")
        self.remove_btn.clicked.connect(self.remove_selected)
        self.clear_btn = QPushButton("목록 지우기")
        self.clear_btn.clicked.connect(self.clear_files)
        btn_row.addWidget(self.add_btn)
        btn_row.addWidget(self.remove_btn)
        btn_row.addWidget(self.clear_btn)
        btn_row.addStretch(1)
        self.count_label = QLabel("")
        self.count_label.setStyleSheet("color: gray;")
        btn_row.addWidget(self.count_label)
        layout.addLayout(btn_row)

        # 출력 옵션
        out_group = QGroupBox("출력 폴더")
        out_layout = QHBoxLayout(out_group)
        self.out_dir_edit = QLineEdit()
        self.out_dir_edit.setPlaceholderText("비워두면 원본과 같은 폴더에 저장")
        out_browse = QPushButton("찾아보기")
        out_browse.clicked.connect(self.browse_out_dir)
        out_layout.addWidget(self.out_dir_edit)
        out_layout.addWidget(out_browse)
        layout.addWidget(out_group)

        # 변환 옵션
        opt_group = QGroupBox("옵션")
        opt_layout = QVBoxLayout(opt_group)

        self.exif_check = QCheckBox("사진 EXIF/개인정보 메타데이터 제거 (GPS 위치, 촬영기기 등)")
        opt_layout.addWidget(self.exif_check)

        self.meta_check = QCheckBox("PDF 문서 속성(작성자/제목/편집기록) 제거")
        opt_layout.addWidget(self.meta_check)

        self.delete_src_check = QCheckBox("변환 후 원본 HWP 파일을 휴지통으로 보내기")
        opt_layout.addWidget(self.delete_src_check)

        self.merge_check = QCheckBox("변환된 PDF를 하나로 병합 (병합본.pdf)")
        opt_layout.addWidget(self.merge_check)

        row_pw = QHBoxLayout()
        self.pw_check = QCheckBox("PDF 열람 암호 설정")
        self.pw_edit = QLineEdit()
        self.pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pw_edit.setPlaceholderText("암호 입력 (저장되지 않음)")
        self.pw_edit.setEnabled(False)
        self.pw_check.toggled.connect(self.pw_edit.setEnabled)
        row_pw.addWidget(self.pw_check)
        row_pw.addWidget(self.pw_edit)
        opt_layout.addLayout(row_pw)

        row_misc = QHBoxLayout()
        self.open_folder_check = QCheckBox("완료 후 결과 폴더 열기")
        row_misc.addWidget(self.open_folder_check)
        row_misc.addStretch(1)
        row_misc.addWidget(QLabel("동시 변환 개수:"))
        self.concurrency_spin = QSpinBox()
        self.concurrency_spin.setRange(1, 6)
        row_misc.addWidget(self.concurrency_spin)
        opt_layout.addLayout(row_misc)

        layout.addWidget(opt_group)

        # 진행 상태
        self.progress = QProgressBar()
        self.progress.setFormat("%v / %m")
        layout.addWidget(self.progress)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status_label)

        # 실행 버튼
        run_row = QHBoxLayout()
        run_row.addStretch(1)
        self.cancel_btn = QPushButton("취소")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.cancel_conversion)
        self.start_btn = QPushButton("변환 시작")
        self.start_btn.setDefault(True)
        self.start_btn.setMinimumWidth(110)
        self.start_btn.clicked.connect(self.start_conversion)
        run_row.addWidget(self.cancel_btn)
        run_row.addWidget(self.start_btn)
        layout.addLayout(run_row)

        self._update_count()

    # ---------- 설정 저장/복원 (암호는 저장하지 않음) ----------
    def _load_settings(self) -> None:
        s = self.settings
        self.out_dir_edit.setText(s.value("out_dir", "", str))
        self.exif_check.setChecked(s.value("strip_exif", True, bool))
        self.meta_check.setChecked(s.value("strip_meta", False, bool))
        self.delete_src_check.setChecked(s.value("delete_source", False, bool))
        self.merge_check.setChecked(s.value("merge", False, bool))
        self.open_folder_check.setChecked(s.value("open_folder", True, bool))
        self.concurrency_spin.setValue(s.value("concurrency", 2, int))

    def _save_settings(self) -> None:
        s = self.settings
        s.setValue("out_dir", self.out_dir_edit.text().strip())
        s.setValue("strip_exif", self.exif_check.isChecked())
        s.setValue("strip_meta", self.meta_check.isChecked())
        s.setValue("delete_source", self.delete_src_check.isChecked())
        s.setValue("merge", self.merge_check.isChecked())
        s.setValue("open_folder", self.open_folder_check.isChecked())
        s.setValue("concurrency", self.concurrency_spin.value())

    # ---------- 드래그앤드롭 (창 전체) ----------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = [url.toLocalFile() for url in event.mimeData().urls()]
        self.add_paths(paths)
        event.acceptProposedAction()

    # ---------- 파일 목록 관리 ----------
    def add_paths(self, paths: list[str]) -> None:
        if self.running:
            return
        collected: list[str] = []
        for p in paths:
            if os.path.isdir(p):
                for root, _dirs, names in os.walk(p):
                    for n in names:
                        if n.lower().endswith(SUPPORTED_EXTS) and not n.startswith("~$"):
                            collected.append(os.path.join(root, n))
            elif p.lower().endswith(SUPPORTED_EXTS):
                collected.append(p)

        for path in collected:
            path = os.path.normpath(path)
            if path in self.files:
                continue
            self.files.append(path)
            row = self.table.rowCount()
            self.table.insertRow(row)
            name_item = QTableWidgetItem(os.path.basename(path))
            name_item.setToolTip(path)
            self.table.setItem(row, 0, name_item)
            self._set_status(row, STATUS_WAIT)

        if not collected:
            QMessageBox.information(self, "안내", "지원하는 .hwp / .hwpx 파일을 찾지 못했습니다.")
        self._update_count()

    def browse_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "변환할 파일 선택", "", "HWP 파일 (*.hwp *.hwpx)"
        )
        if paths:
            self.add_paths(paths)

    def browse_out_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "출력 폴더 선택", self.out_dir_edit.text())
        if d:
            self.out_dir_edit.setText(os.path.normpath(d))

    def clear_files(self) -> None:
        if self.running:
            return
        self.files.clear()
        self.table.setRowCount(0)
        self._update_count()

    def remove_selected(self) -> None:
        if self.running:
            return
        rows = sorted({idx.row() for idx in self.table.selectedIndexes()}, reverse=True)
        for row in rows:
            del self.files[row]
            self.table.removeRow(row)
        self._update_count()

    def _update_count(self) -> None:
        n = len(self.files)
        self.count_label.setText(f"{n}개 파일" if n else "")
        self.start_btn.setEnabled(n > 0 and not self.running)

    def _set_status(self, row: int, status: str, message: str = "", tooltip: str = "") -> None:
        status_item = QTableWidgetItem(status)
        status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        if status in STATUS_COLORS:
            status_item.setForeground(QBrush(QColor(STATUS_COLORS[status])))
        self.table.setItem(row, 1, status_item)
        msg_item = QTableWidgetItem(message)
        msg_item.setToolTip(tooltip or message)
        self.table.setItem(row, 2, msg_item)

    def _open_row(self, row: int, _col: int) -> None:
        """완료된 행은 결과 PDF를, 아니면 원본 파일을 연다."""
        target = None
        if row < len(self.results) and self.results[row] and self.results[row].success:
            target = self.results[row].pdf_path
        elif row < len(self.files):
            target = self.files[row]
        if target and os.path.exists(target):
            os.startfile(target)  # noqa: S606

    def _set_running(self, running: bool) -> None:
        self.running = running
        for w in (self.add_btn, self.remove_btn, self.clear_btn):
            w.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        self._update_count()

    # ---------- 변환 실행 ----------
    def start_conversion(self) -> None:
        if not self.files or self.running:
            return

        try:
            check_setup()
        except ConversionSetupError as e:
            QMessageBox.critical(self, "변환 준비 안 됨", str(e))
            return

        if self.pw_check.isChecked() and not self.pw_edit.text():
            QMessageBox.warning(self, "안내", "PDF 열람 암호를 입력하세요.")
            return

        out_dir = self.out_dir_edit.text().strip() or None
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        options = ConvertOptions(
            strip_exif=self.exif_check.isChecked(),
            strip_doc_metadata=self.meta_check.isChecked(),
            delete_source=self.delete_src_check.isChecked(),
            password=self.pw_edit.text() if self.pw_check.isChecked() else "",
        )
        self._save_settings()
        self._options = options

        self.pool.setMaxThreadCount(self.concurrency_spin.value())
        self._set_running(True)
        self.progress.setMaximum(len(self.files))
        self.progress.setValue(0)
        self.status_label.setText("")
        self.pending = len(self.files)
        self.results = [None] * len(self.files)
        self.cancel_token = CancelToken()

        for row in range(self.table.rowCount()):
            self._set_status(row, STATUS_WAIT)

        pdf_paths = unique_pdf_paths(self.files, out_dir)
        for i, (path, pdf_path) in enumerate(zip(self.files, pdf_paths)):
            task = ConversionTask(i, path, pdf_path, options, self.cancel_token)
            task.signals.started.connect(self._on_started)
            task.signals.finished.connect(self._on_finished)
            self.pool.start(task)

    def cancel_conversion(self) -> None:
        if not self.running:
            return
        self.cancel_token.cancelled = True
        self.cancel_btn.setEnabled(False)
        self.status_label.setText("취소 중… (지금 변환 중인 파일은 끝까지 진행됩니다)")

    def _on_started(self, index: int) -> None:
        self._set_status(index, STATUS_RUN)

    def _on_finished(self, result: TaskResult) -> None:
        self.results[result.index] = result
        if result.cancelled:
            self._set_status(result.index, STATUS_CANCEL)
        elif result.success:
            self._set_status(result.index, STATUS_DONE, result.message, result.pdf_path or "")
        else:
            first_line = result.message.splitlines()[0] if result.message else ""
            self._set_status(result.index, STATUS_FAIL, first_line, result.message)

        self.pending -= 1
        self.progress.setValue(len(self.files) - self.pending)
        if self.pending == 0:
            self._on_all_done()

    def _on_all_done(self) -> None:
        close_all_converters()
        self._set_running(False)

        ok_pdfs = [r.pdf_path for r in self.results if r and r.success and r.pdf_path]
        fail_count = sum(1 for r in self.results if r and not r.success and not r.cancelled)
        cancel_count = sum(1 for r in self.results if r and r.cancelled)

        parts = [f"성공 {len(ok_pdfs)}개"]
        if fail_count:
            parts.append(f"실패 {fail_count}개")
        if cancel_count:
            parts.append(f"취소 {cancel_count}개")
        text = "완료: " + ", ".join(parts)
        if fail_count:
            text += f"\n실패 원인은 '메시지' 칸에 마우스를 올리거나 로그 파일에서 확인하세요: {LOG_PATH}"

        out_dir = self.out_dir_edit.text().strip() or (
            os.path.dirname(ok_pdfs[0]) if ok_pdfs else os.path.dirname(self.files[0]) if self.files else ""
        )

        if self.merge_check.isChecked() and len(ok_pdfs) > 1:
            merged_path = os.path.join(out_dir, "병합본.pdf")
            if os.path.exists(merged_path):
                merged_path = os.path.join(out_dir, f"병합본_{datetime.now():%Y%m%d_%H%M%S}.pdf")
            try:
                merge_pdfs(ok_pdfs, merged_path, password=self._options.password)
                text += f"\n병합본: {merged_path}"
            except Exception as e:  # noqa: BLE001
                QMessageBox.warning(self, "병합 실패", str(e))

        self.status_label.setText(text)

        if self.open_folder_check.isChecked() and ok_pdfs and os.path.isdir(out_dir):
            subprocess.Popen(["explorer", os.path.normpath(out_dir)])

    def closeEvent(self, event) -> None:
        if self.running:
            answer = QMessageBox.question(
                self, "변환 중", "변환이 진행 중입니다. 지금 변환 중인 파일까지만 마치고 종료할까요?"
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.cancel_token.cancelled = True
            self.pool.waitForDone()
            close_all_converters()
        self._save_settings()
        event.accept()
