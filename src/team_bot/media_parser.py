"""Untrusted-file parser entry point. Runs in a bounded subprocess without secrets.

No arbitrary archive extraction, macros, document scripts or network fetching.
"""
import base64
import io
import json
import os
from pathlib import Path, PurePosixPath
import resource
import subprocess
import sys
import tempfile
import zipfile


MAX_TEXT = 48000


def deny_network():
    """Kernel-enforced filter inherited by OCR/FFmpeg children; fail closed."""
    import ctypes
    import errno
    lib = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    context = lib.seccomp_init(0x7fff0000)
    if not context:
        raise RuntimeError("sandbox_init_failed")
    try:
        for name in (b"socket", b"socketpair", b"connect", b"bind", b"listen", b"accept", b"accept4", b'socketcall'):
            number = lib.seccomp_syscall_resolve_name(name)
            if number >= 0 and lib.seccomp_rule_add(context, 0x00050000 | errno.EPERM, number, 0) != 0:
                raise RuntimeError("sandbox_rule_failed")
        if lib.seccomp_load(context) != 0:
            raise RuntimeError("sandbox_load_failed")
    finally:
        lib.seccomp_release(context)


def check_zip(path, lite=False):
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        if lite and (len(infos) > 400 or sum(i.file_size for i in infos) > 12_000_000):
            raise ValueError('lite_archive_limit')
        if len(infos) > 1000 or sum(i.file_size for i in infos) > 100_000_000:
            raise ValueError("archive_limit")
        names = set()
        for info in infos:
            name = PurePosixPath(info.filename.replace("\\", "/"))
            if name.is_absolute() or ".." in name.parts or ":" in str(name):
                raise ValueError("unsafe_archive_path")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("archive_symlink")
            if info.flag_bits & 1 or "vbaproject" in str(name).lower():
                raise ValueError("encrypted_or_macro")
            if info.file_size > 1_000_000 and info.file_size / max(1, info.compress_size) > 100:
                raise ValueError("archive_ratio")
            names.add(str(name))
        return names


def run_command(args, timeout=60):
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error:
        result = subprocess.run(args, stdout=output, stderr=error, timeout=timeout, check=False,
                                env={"PATH": os.environ["PATH"], "HOME": "/tmp", "OMP_THREAD_LIMIT": "1"})
        if result.returncode:
            raise ValueError("tool_failed")
        if output.tell() > 2_000_000:
            raise ValueError("output_limit")
        output.seek(0)
        return output.read()


def ocr(image):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "page.png"
        image.save(path, format="PNG")
        return run_command(["tesseract", str(path), "stdout", "-l", "rus+eng"], 45).decode("utf-8")


def normalized_image(image):
    if image.width * image.height > 20_000_000:
        raise ValueError("pixel_limit")
    image = image.convert("RGB")
    image.thumbnail((1024, 1024))
    output = io.BytesIO()
    image.save(output, "JPEG", quality=75)
    return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode()


def extract(path: Path, kind: str, asr=False, lite=False):
    import magic
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 20_000_000
    mime = magic.from_file(str(path), mime=True)
    text = ""
    images = []
    notice = ""
    if lite and (path.stat().st_size > 3_000_000 or kind == 'video'):
        raise ValueError('lite_limit')
    if path.stat().st_size > (15_000_000 if kind == "video" else 10_000_000):
        raise ValueError("byte_limit")
    if mime in ("image/jpeg", "image/png", "image/webp"):
        with Image.open(path) as image:
            if image.width * image.height > 20_000_000 or getattr(image, "n_frames", 1) > 1:
                raise ValueError("image_limit")
            if lite and image.width * image.height > 4_000_000:
                raise ValueError('lite_pixels')
            image.load()
            if lite:
                image.thumbnail((1600, 1600))
            else:
                images = [normalized_image(image)]
            if lite:
                images = [normalized_image(image)]
            try:
                recognized = ocr(image)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                recognized = ''
            if recognized.strip():
                text = "Фото, OCR (возможны ошибки):\n" + recognized
    elif mime == "application/pdf":
        from pypdf import PdfReader
        reader = PdfReader(path)
        if reader.is_encrypted or len(reader.pages) > 100:
            raise ValueError("pdf_limit")
        if lite and len(reader.pages) > 12:
            raise ValueError('lite_pages')
        pdf = None
        ocr_count = 0
        fragments = []
        for number, page in enumerate(reader.pages):
            piece = (page.extract_text() or "")[:MAX_TEXT]
            if lite and not piece.strip():
                notice = 'Обнаружена страница без текста. В лёгком режиме сканы PDF не распознаются.'
                continue
            if not lite and len(piece.strip()) < 30:
                import pypdfium2 as pdfium
                if ocr_count >= 20:
                    notice = "Пропущены сканы сверх лимита 20 OCR-страниц."
                    continue
                pdf = pdf or pdfium.PdfDocument(str(path))
                rendered = pdf[number]
                width, height = rendered.get_size()
                if width * height * 4 > 20_000_000:
                    raise ValueError("pdf_pixel_limit")
                bitmap = rendered.render(scale=2)
                image = bitmap.to_pil()
                piece = ocr(image)
                image.close()
                bitmap.close()
                rendered.close()
                ocr_count += 1
            fragments.append(f"[Страница {number + 1}]\n{piece}")
            if sum(map(len, fragments)) >= MAX_TEXT:
                notice += " Достигнут предел извлечённого текста."
                break
        text = "\n".join(fragments)[:MAX_TEXT]
        if pdf:
            pdf.close()
    elif mime in ("application/zip", "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"):
        names = check_zip(path, lite=lite)
        if "word/document.xml" in names:
            from docx import Document
            from docx.text.paragraph import Paragraph
            from docx.table import Table
            doc = Document(str(path))
            parts, size = [], 0
            for block in doc.element.body.iterchildren():
                if block.tag.endswith('}p'):
                    lines = [Paragraph(block, doc).text]
                elif block.tag.endswith('}tbl'):
                    lines = (' | '.join(cell.text for cell in row.cells) for row in Table(block, doc).rows)
                else:
                    continue
                for line in lines:
                    size += len(line) + 1
                    if size > MAX_TEXT:
                        notice = 'Документ обработан частично: лимит текста.'
                        break
                    parts.append(line)
                if notice:
                    break
            text = '\n'.join(parts)
        elif "xl/workbook.xml" in names:
            from openpyxl import load_workbook
            # Worker paths are opaque IDs without .xlsx; pass a stream, not a filename.
            with path.open('rb') as stream:
                book = load_workbook(stream, read_only=True, data_only=False, keep_links=False)
                try:
                    parts, cells, size = [], 0, 0
                    warning = 'Таблица обработана частично: лимит строк, ячеек или текста.'
                    for sheet in book.worksheets[:20]:
                        parts.append('Лист: ' + sheet.title)
                        size += len(parts[-1]) + 1
                        if (sheet.max_column or 0) > 40 or (sheet.max_row or 0) > 2000:
                            notice = warning
                        width = min(sheet.max_column or 40, 40)
                        for number, row in enumerate(sheet.iter_rows(max_row=2001, max_col=width), 1):
                            cells += len(row)
                            if number > 2000 or cells > (10000 if lite else 20000):
                                notice = warning
                                break
                            values = []
                            for cell in row:
                                if cell.data_type == 'f':
                                    notice = 'В таблице есть формулы. Значения не вычислялись.'
                                    values.append('[формула]')
                                else:
                                    values.append('' if cell.value is None else str(cell.value))
                            if not any(values):
                                continue
                            line = f'{number}: ' + ' | '.join(values).rstrip(' |')
                            size += len(line) + 1
                            if size > MAX_TEXT:
                                notice = warning
                                break
                            parts.append(line)
                        if size > MAX_TEXT or cells > (10000 if lite else 20000):
                            break
                    if len(book.worksheets) > 20:
                        notice = warning
                    text = '\n'.join(parts)[:MAX_TEXT]
                finally:
                    book.close()
        else:
            raise ValueError("unsupported_archive")
    elif mime.startswith("text/") or mime in ("application/csv",):
        raw = path.read_bytes()
        from .text_decoding import decode_text
        decoded = decode_text(raw)
        text = decoded[:MAX_TEXT]
        if len(decoded) > MAX_TEXT:
            notice = "Текст обрезан по лимиту."
    elif kind == "video" and mime in ("video/mp4", "video/webm", "video/x-matroska", "video/quicktime"):
        info = json.loads(run_command(["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
                                      "-show_format", "-show_streams", "-of", "json", str(path)], 15))
        duration = float(info["format"].get("duration", 0))
        stream = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
        if not stream or not 0 < duration <= 180 or stream.get("width", 0) > 1920 or stream.get("height", 0) > 1080:
            raise ValueError("video_limit")
        if stream.get("codec_name") not in ("h264", "hevc", "vp8", "vp9", "av1"):
            raise ValueError("video_codec")
        fragments = []
        with tempfile.TemporaryDirectory() as folder:
            for i in range(min(12, max(1, int(duration // 15) + 1))):
                stamp = min(duration - .1, i * max(15, duration / 12))
                frame = Path(folder) / f"{i}.jpg"
                run_command(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                             "-ss", str(stamp), "-i", str(path), "-frames:v", "1", "-threads", "1",
                             "-vf", "scale=1024:576:force_original_aspect_ratio=decrease", str(frame)], 15)
                with Image.open(frame) as image:
                    fragments.append(f"[Кадр {stamp:.1f} сек, OCR]\n" + ocr(image))
                    if len(images) < 4:
                        images.append(normalized_image(image))
            if asr:
                binary = Path("/opt/whisper/whisper-cli")
                model = Path("/models/ggml-base.bin")
                if binary.exists() and model.exists():
                    audio = Path(folder) / "audio.wav"
                    run_command(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                        "-i", str(path), "-t", "180", "-vn", "-ar", "16000", "-ac", "1", str(audio)], 30)
                    speech = run_command([str(binary), "-m", str(model), "-f", str(audio),
                                          "-l", "auto", "-t", "2"], 300).decode("utf-8", errors="replace")
                    fragments.append("[Речь, ASR: возможны ошибки]\n" + speech)
                else:
                    notice += " ASR не установлен; речь не анализировалась."
            else:
                notice += " Речь не анализировалась (ASR выключен)."
        text = "\n".join(fragments)[:MAX_TEXT]
        notice += " Выборка до 12 кадров; промежуточные события могут быть пропущены. Vision — до 4 кадров."
    else:
        raise ValueError("unsupported_type")
    pieces = [text[i:i + 6000] for i in range(0, len(text), 6000)][:8]
    return {"chunks": pieces, "images": images, "notice": notice}


def main():
    deny_network()
    lite = '--lite' in sys.argv
    resource.setrlimit(resource.RLIMIT_CPU, (60, 65) if lite else (300, 310))
    memory = 256 * 1024 * 1024 if lite else 2_500_000_000
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_FSIZE, (100_000_000, 100_000_000))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    os.umask(0o077)
    try:
        result = extract(Path(sys.argv[1]), sys.argv[2], "--asr" in sys.argv, lite=lite)
        sys.stdout.write(json.dumps(result, ensure_ascii=False))
    except Exception:
        sys.stdout.write('{"error":"unsafe_or_unsupported_file"}')
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
