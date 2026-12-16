"""Explicit user-selected document text for voice questions. No directory crawling."""

import json
import os
import sys
import threading
import zipfile
from pathlib import Path
from xml.etree import ElementTree

TEXT_TYPES = {'.txt', '.md', '.csv', '.json', '.yaml', '.yml', '.py', '.js', '.ts', '.tsx', '.jsx',
              '.html', '.css', '.sql', '.log', '.rst',
              '.c', '.h', '.cpp', '.cc', '.cxx', '.hpp', '.hh', '.cs', '.java', '.kt', '.go', '.rs',
              '.swift', '.php', '.rb', '.sh', '.ps1', '.xml', '.toml', '.ini'}
SUPPORTED_TYPES = TEXT_TYPES | {'.pdf', '.docx'}
MAX_FILES = 20
MAX_CHARS = 300_000


def folder_paths(directory):
    """List candidates for explicit selection; never follow links or scan dependencies."""
    result = []
    visited = 0

    def fail(error):
        raise error

    for parent, directories, files in os.walk(directory, onerror=fail, followlinks=False):
        visited += len(directories) + len(files)
        if visited > 5000:
            raise ValueError('Папка слишком большая для выбора. Выберите конкретную подпапку или отдельные файлы.')
        directories[:] = sorted(name for name in directories
                                if not name.startswith('.') and name not in {'node_modules', '__pycache__', 'venv'}
                                and not (Path(parent) / name).is_symlink())
        for name in sorted(files):
            path = Path(parent) / name
            if name.startswith('.') or path.suffix.lower() not in SUPPORTED_TYPES or path.is_symlink():
                continue
            # Generated dumps (Lighthouse reports, minified bundles) exceed the context alone and
            # used to make the whole folder fail; pick them as single files if really needed.
            if path.suffix.lower() in TEXT_TYPES and path.stat().st_size > MAX_CHARS:
                continue
            result.append(str(path))
    return result


def validate_paths(paths):
    if len(paths) > MAX_FILES:
        raise ValueError(f'Можно выбрать не больше {MAX_FILES} файлов.')
    result = []
    for value in paths:
        path = Path(value).expanduser().resolve(strict=True)
        if not path.is_file() or path.suffix.lower() not in SUPPORTED_TYPES:
            raise ValueError(f'Неподдерживаемый файл: {path.name}. Используйте текст, PDF или DOCX.')
        limit = 20_000_000 if path.suffix.lower() in {'.pdf', '.docx'} else 2_000_000
        if path.stat().st_size > limit:
            raise ValueError(f'Слишком большой файл: {path.name}. Максимум {limit // 1_000_000} МБ.')
        if str(path) not in result:
            result.append(str(path))
    return tuple(result)


class FileContext:
    def __init__(self):
        self._cache = {}
        self._lock = threading.Lock()

    def _read(self, path):
        stat = path.stat()
        stamp = (str(path), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        with self._lock:
            cached = self._cache.get(stamp)
        if cached is not None:
            return cached
        if path.suffix.lower() == '.pdf':
            if sys.platform == 'win32':
                from pypdf import PdfReader
                from pypdf.errors import PdfReadError
                try:
                    document = PdfReader(path)
                    if document.is_encrypted:
                        raise ValueError(f'Не удалось прочитать PDF: {path.name}. Проверьте пароль.')
                    page_count = len(document.pages)
                    read_page = lambda index: document.pages[index].extract_text() or ''
                except PdfReadError as error:
                    raise ValueError(f'Не удалось прочитать PDF: {path.name}.') from error
            else:
                from Quartz import PDFDocument
                from Foundation import NSURL
                document = PDFDocument.alloc().initWithURL_(NSURL.fileURLWithPath_(str(path)))
                if document is None or document.isLocked():
                    raise ValueError(f'Не удалось прочитать PDF: {path.name}. Проверьте пароль.')
                page_count = document.pageCount()
                read_page = lambda index: str(document.pageAtIndex_(index).string() or '')
            if page_count > 1000:
                raise ValueError(f"Слишком много страниц в {path.name}. Максимум 1000.")
            pages = []
            length = 0
            missing = []
            for index in range(page_count):
                text = read_page(index)
                length += len(text)
                if length > MAX_CHARS:
                    raise ValueError(f'Слишком много текста в {path.name}. Выберите нужные страницы отдельно.')
                if text.strip():
                    pages.append({'page': index + 1, 'text': text})
                else:
                    missing.append(index + 1)
            if missing:
                pages_text = ', '.join(map(str, missing[:20]))
                raise ValueError(f'PDF {path.name}: страницы без извлекаемого текста ({pages_text}). '
                                 'Возможно, это сканы или пустые страницы. Для сканов нужен OCR; '
                                 'уберите пустые страницы, чтобы использовать весь документ без пропусков.')
            content = pages
        elif path.suffix.lower() == '.docx':
            with zipfile.ZipFile(path) as archive:
                info = archive.getinfo('word/document.xml')
                if info.file_size > 4_000_000:
                    raise ValueError(f'Слишком много текста в {path.name}.')
                root = ElementTree.fromstring(archive.read(info))
            namespace = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
            lines = []
            for paragraph in root.findall('.//w:p', namespace):
                pieces = []
                for element in paragraph.iter():
                    if element.tag == '{' + namespace['w'] + '}t':
                        pieces.append(element.text or '')
                    elif element.tag == '{' + namespace['w'] + '}tab':
                        pieces.append('\t')
                    elif element.tag in {'{' + namespace['w'] + '}br', '{' + namespace['w'] + '}cr'}:
                        pieces.append('\n')
                lines.append(''.join(pieces))
            content = self._lines('\n'.join(lines), path.name)
        else:
            data = path.read_bytes()
            try:
                text = data.decode('utf-8-sig')
            except UnicodeDecodeError:
                text = data.decode('utf-16') if data.startswith((b'\xff\xfe', b'\xfe\xff')) else data.decode('cp1251')
            if '\x00' in text:
                raise ValueError(f'Это не текстовый файл: {path.name}.')
            content = self._lines(text, path.name)
        if not content:
            raise ValueError(f'Нет извлекаемого текста: {path.name}. Для скана PDF сначала нужен OCR.')
        after = path.stat()
        if (after.st_mtime_ns, after.st_ctime_ns, after.st_size) != stamp[1:]:
            raise ValueError(f'Файл {path.name} изменился во время чтения. Повторите запрос.')
        with self._lock:
            self._cache = {key: value for key, value in self._cache.items() if key[0] != str(path)}
            self._cache[stamp] = content
            while len(self._cache) > MAX_FILES:
                self._cache.pop(next(iter(self._cache)))
        return content

    @staticmethod
    def _lines(text, name='файле'):
        if len(text) > MAX_CHARS:
            raise ValueError(f'Слишком много текста в {name} ({len(text):,} символов, лимит {MAX_CHARS:,}). '
                             'Уберите этот файл из выбора.')
        if not text.strip():
            return []
        # Match editor lines: CRLF/CR/LF only; Unicode separators belong to the code.
        lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
        return [{'line': index, 'text': line} for index, line in enumerate(lines, 1)]

    def load(self, paths):
        if not paths:
            raise ValueError('Добавьте документы кнопкой «Файлы…», затем задайте вопрос вслух.')
        paths = validate_paths(paths)
        documents = [{'source': f'F{index}', 'name': Path(value).name, 'content': self._read(Path(value))}
                     for index, value in enumerate(paths, 1)]
        payload = json.dumps(documents, ensure_ascii=False)
        if len(payload) > MAX_CHARS:
            raise ValueError(f'Общий контекст слишком большой (лимит {MAX_CHARS} символов). Уберите лишние файлы.')
        return payload, tuple(f'F{index}: {Path(value).name}' for index, value in enumerate(paths, 1))
