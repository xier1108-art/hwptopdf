"""변환된 PDF에 대한 개인정보 보호 후처리.

- 이미지 EXIF 제거: 문서에 삽입된 사진(특히 휴대폰으로 찍은 사진)에는
  GPS 위치, 촬영 기기, 촬영 시각 같은 EXIF 메타데이터가 그대로 남아있을 수 있다.
  이미지를 픽셀 단위로 다시 인코딩해 이런 메타데이터를 제거한다.
- PDF 문서 메타데이터 제거: 작성자/회사명/이전 편집기록 등 문서 속성 제거.
- 비밀번호 설정 / 여러 PDF 병합은 부가 옵션으로 함께 제공한다.
"""

from __future__ import annotations

import os

import fitz  # PyMuPDF
import pikepdf


# JPEG 마커 중 지울 것: APP1(EXIF/XMP — GPS·촬영기기), APP13(Photoshop IPTC), COM(주석).
# APP0(JFIF), APP2(ICC 색상 프로필), APP14(Adobe — CMYK 색 변환에 필요)는 남겨야
# 이미지 색이 그대로 유지된다.
_JPEG_STRIP_MARKERS = {0xE1, 0xED, 0xFE}


def _strip_jpeg_metadata(data: bytes) -> bytes | None:
    """JPEG 바이트에서 메타데이터 세그먼트만 잘라낸다 (재압축 없음 → 화질 손실 0).

    지울 것이 없거나 JPEG 구조가 예상과 다르면 None.
    """
    if data[:2] != b"\xff\xd8":
        return None
    out = bytearray(data[:2])
    i = 2
    removed = False
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xDA:  # SOS: 여기부터는 압축된 이미지 데이터 — 그대로 복사
            out += data[i:]
            return bytes(out) if removed else None
        length = int.from_bytes(data[i + 2:i + 4], "big")
        segment = data[i:i + 2 + length]
        if marker in _JPEG_STRIP_MARKERS:
            removed = True
        else:
            out += segment
        i += 2 + length
    return None


def strip_image_exif(pdf_path: str) -> int:
    """PDF에 들어있는 사진의 EXIF/메타데이터(GPS 위치, 촬영기기 등)를 제거한다.

    EXIF가 붙어있을 수 있는 건 JPEG(DCTDecode) 이미지뿐이다. PNG 계열(Flate) 이미지
    스트림은 PDF 안에서 픽셀 데이터만 담고 있어 메타데이터가 없으므로 건드리지 않는다.
    (예전 구현은 PNG 계열 이미지까지 PNG 파일 바이트로 덮어써서 이미지가 검게 깨졌다.)

    처리된 이미지 개수를 반환.
    """
    doc = fitz.open(pdf_path)
    cleaned = 0

    for xref in range(1, doc.xref_length()):
        try:
            if doc.xref_get_key(xref, "Subtype")[1] != "/Image":
                continue
            if "DCTDecode" not in doc.xref_get_key(xref, "Filter")[1]:
                continue
            stripped = _strip_jpeg_metadata(doc.xref_stream_raw(xref))
            if stripped is None:
                continue
            # compress=0: JPEG 바이트를 그대로 넣는다. 이때 /Filter 가 지워지므로 다시 지정.
            doc.update_stream(xref, stripped, compress=0)
            doc.xref_set_key(xref, "Filter", "/DCTDecode")
            cleaned += 1
        except Exception:  # noqa: BLE001
            continue

    if cleaned:
        tmp_path = pdf_path + ".tmp"
        doc.save(tmp_path, garbage=4, deflate=True)
        doc.close()
        os.replace(tmp_path, pdf_path)
    else:
        doc.close()

    return cleaned


def strip_document_metadata(pdf_path: str) -> None:
    """작성자, 제목, 생성 프로그램 등 PDF 문서 속성을 제거한다."""
    doc = fitz.open(pdf_path)
    doc.set_metadata({})
    try:
        doc.del_xml_metadata()
    except Exception:  # noqa: BLE001
        pass
    tmp_path = pdf_path + ".tmp"
    doc.save(tmp_path, garbage=4, deflate=True)
    doc.close()
    os.replace(tmp_path, pdf_path)


def set_password(pdf_path: str, password: str) -> None:
    """PDF 열람 암호를 설정한다."""
    with pikepdf.open(pdf_path, allow_overwriting_input=True) as pdf:
        pdf.save(
            pdf_path,
            encryption=pikepdf.Encryption(user=password, owner=password, R=6),
        )


def merge_pdfs(pdf_paths: list[str], output_path: str, password: str = "") -> None:
    """여러 PDF를 하나의 파일로 병합한다.

    password: 개별 PDF에 걸린 열람 암호 (있으면 그걸로 열고, 병합본에도 같은 암호를 건다).
    """
    merged = pikepdf.Pdf.new()
    sources = []
    try:
        for path in pdf_paths:
            src = pikepdf.open(path, password=password)
            sources.append(src)
            merged.pages.extend(src.pages)
        out_dir = os.path.dirname(output_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        if password:
            merged.save(output_path, encryption=pikepdf.Encryption(user=password, owner=password, R=6))
        else:
            merged.save(output_path)
    finally:
        merged.close()
        for src in sources:
            src.close()


def send_to_recycle_bin(path: str) -> None:
    """파일을 휴지통으로 보낸다 (영구 삭제가 아니라 복구 가능)."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 0x4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW(
        wFunc=FO_DELETE,
        pFrom=os.path.abspath(path) + "\0",  # 이중 NUL 종료 문자열
        fFlags=FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI,
    )
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if result != 0:
        raise OSError(f"휴지통으로 보내지 못했습니다 (코드 {result})")
