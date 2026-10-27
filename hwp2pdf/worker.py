"""PyQt6 QThreadPool 기반 배치 변환 워커.

LibreOffice 프로필 복사(수십 MB)는 비싸므로 HwpConverter는 작업 스레드마다 하나만
만들어 그 스레드에서 처리하는 모든 파일에 재사용한다. 배치가 끝나면
close_all_converters()로 임시 프로필을 정리한다.
"""

from __future__ import annotations

import logging
import os
import threading
import traceback
from dataclasses import dataclass

from PyQt6.QtCore import QObject, QRunnable, pyqtSignal

from .converter import HwpConverter
from .privacy import send_to_recycle_bin, set_password, strip_document_metadata, strip_image_exif

log = logging.getLogger(__name__)

_local = threading.local()
_lock = threading.Lock()
_converters: list[HwpConverter] = []
_generation = 0  # close_all_converters() 이후 스레드에 남은 옛 변환기를 무효화


def _converter_for_this_thread() -> HwpConverter:
    if getattr(_local, "generation", None) != _generation or _local.converter is None:
        conv = HwpConverter()
        with _lock:
            _converters.append(conv)
        _local.converter = conv
        _local.generation = _generation
    return _local.converter


def close_all_converters() -> None:
    global _generation
    with _lock:
        for conv in _converters:
            conv.close()
        _converters.clear()
        _generation += 1


@dataclass
class ConvertOptions:
    strip_exif: bool = True
    strip_doc_metadata: bool = False
    delete_source: bool = False
    password: str = ""


@dataclass
class TaskResult:
    index: int
    src_path: str
    pdf_path: str | None
    success: bool
    message: str = ""
    cancelled: bool = False


class CancelToken:
    def __init__(self):
        self.cancelled = False


class WorkerSignals(QObject):
    started = pyqtSignal(int)
    finished = pyqtSignal(object)  # TaskResult


class ConversionTask(QRunnable):
    def __init__(self, index: int, src_path: str, pdf_path: str, options: ConvertOptions, cancel: CancelToken):
        super().__init__()
        self.index = index
        self.src_path = src_path
        self.pdf_path = pdf_path
        self.options = options
        self.cancel = cancel
        self.signals = WorkerSignals()

    def run(self) -> None:
        if self.cancel.cancelled:
            self.signals.finished.emit(TaskResult(self.index, self.src_path, None, False, "취소됨", cancelled=True))
            return
        self.signals.started.emit(self.index)
        try:
            _converter_for_this_thread().convert(self.src_path, self.pdf_path)

            if self.options.strip_exif:
                strip_image_exif(self.pdf_path)
            if self.options.strip_doc_metadata:
                strip_document_metadata(self.pdf_path)
            if self.options.password:
                set_password(self.pdf_path, self.options.password)

            message = "완료"
            if self.options.delete_source:
                try:
                    send_to_recycle_bin(self.src_path)
                    message = "완료 (원본은 휴지통으로)"
                except OSError as e:
                    message = f"완료 (원본 삭제 실패: {e})"

            log.info("변환 성공: %s -> %s", self.src_path, self.pdf_path)
            self.signals.finished.emit(TaskResult(self.index, self.src_path, self.pdf_path, True, message))
        except Exception as e:  # noqa: BLE001
            log.error("변환 실패: %s\n%s", self.src_path, traceback.format_exc())
            self.signals.finished.emit(
                TaskResult(self.index, self.src_path, None, False, str(e) or repr(e))
            )


def unique_pdf_paths(src_paths: list[str], output_dir: str | None) -> list[str]:
    """원본마다 겹치지 않는 PDF 경로를 미리 정한다.

    다른 폴더의 같은 이름 파일을 한 출력 폴더로 모으면 서로 덮어쓰므로 (2), (3)… 을 붙인다.
    동시 변환 중에 경로가 정해지면 경쟁이 생기므로 시작 전에 메인 스레드에서 한 번에 계산한다.
    """
    taken: set[str] = set()
    result = []
    for src in src_paths:
        out_dir = output_dir or os.path.dirname(src)
        base = os.path.splitext(os.path.basename(src))[0]
        candidate = os.path.join(out_dir, base + ".pdf")
        n = 2
        while os.path.normcase(candidate) in taken:
            candidate = os.path.join(out_dir, f"{base} ({n}).pdf")
            n += 1
        taken.add(os.path.normcase(candidate))
        result.append(candidate)
    return result
