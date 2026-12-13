"""精读文档解析：只读正文，不渲染、不访问外部资源。"""
import io
import json
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

PDF = 'application/pdf'
DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
MAX_CHARS = 14000
MAX_PAGES = 30
MIB = 1024 * 1024
_SLOTS = threading.BoundedSemaphore(2)


class StudyError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code = status, code
        super().__init__(message)


def _limit():
    return StudyError(413, 'DOCUMENT_LIMIT', '文档超出精读范围：PDF 最多 30 页，正文最多 14,000 字。请拆分后上传。')


def _missing():
    return StudyError(503, 'DOCUMENT_PARSER_MISSING', '服务未安装文档解析依赖，请管理员安装 backend/demo/requirements.txt。')


def _pdf_pages(raw):
    try:
        import pypdfium2 as pdfium
    except ImportError:
        raise _missing() from None
    if not raw.startswith(b'%PDF-'):
        raise ValueError('format')
    pages = []
    size = 0
    with pdfium.PdfDocument(raw) as doc:
        if not len(doc): raise ValueError('empty')
        if len(doc) > MAX_PAGES: raise _limit()
        for i in range(len(doc)):
            page = doc[i]
            try:
                textpage = page.get_textpage()
                try:
                    if textpage.count_chars() + size > MAX_CHARS: raise _limit()
                    text = textpage.get_text_bounded().replace('\r\n','\n').strip()
                finally:
                    textpage.close()
            finally:
                page.close()
            if not text:
                raise StudyError(422,'PDF_NO_TEXT',f'PDF 第 {i+1} 页无可提取文字（可能是扫描页或空白页）。请先 OCR、删除空白页，或将该页作为图片上传。')
            size += len(text) + (2 if i else 0)
            if size > MAX_CHARS: raise _limit()
            pages.append({'page':i+1,'text':text})
    return pages


def _docx_text(raw):
    try:
        from defusedxml.ElementTree import fromstring
    except ImportError:
        raise _missing() from None
    w = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries)>256 or sum(i.file_size for i in entries)>20*MIB: raise _limit()
        if len(set(i.filename for i in entries))!=len(entries): raise ValueError('ambiguous parts')
        def part(name,cap):
            info = archive.getinfo(name)
            if info.file_size > cap or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED): raise _limit()
            with archive.open(info) as stream: data = stream.read(cap+1)
            if len(data)>cap: raise _limit()
            return fromstring(data,forbid_dtd=True)
        manifest = part('[Content_Types].xml',128*1024)
        if not any(x.get('PartName')=='/word/document.xml' and x.get('ContentType')=='application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml' for x in manifest): raise ValueError('not DOCX')
        root = part('word/document.xml',2*MIB)
    body = root.find(w+'body')
    if root.tag!=w+'document' or body is None: raise ValueError('missing body')
    lines = []; size = 0
    for para in body.iter(w+'p'):
        line = ''.join((node.text or '') if node.tag==w+'t' else '\t' if node.tag==w+'tab' else '\n' for node in para.iter() if node.tag in (w+'t',w+'tab',w+'br',w+'cr')).strip()
        if line:
            size += len(line) + bool(lines)
            if size>MAX_CHARS: raise _limit()
            lines.append(line)
    if not lines: raise StudyError(422,'DOCX_NO_TEXT','DOCX 没有可提取的正文文字；请将图片页作为图片上传。')
    return '\n'.join(lines)


def extract_document(mime,raw):
    if not _SLOTS.acquire(blocking=False): raise StudyError(503,'PARSER_BUSY','文档解析繁忙，请稍后重试。')
    try:
        # 独立进程隔离原生解析器；超时终止，容器内另设地址空间上限。
        try:
            p = subprocess.run([sys.executable, str(Path(__file__).resolve()), mime],input=raw,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=12,check=False)
        except subprocess.TimeoutExpired:
            raise StudyError(422,'PARSER_TIMEOUT','文档解析超时，请拆分后上传。') from None
        if p.returncode or not p.stdout: raise StudyError(422,'DOCUMENT_CONTENT','无法解析文档，请检查文件格式或移除密码保护。')
        data = json.loads(p.stdout)
        if 'error' in data: raise StudyError(*data['error'])
        return data['text'],data.get('pages')
    finally:
        _SLOTS.release()


if __name__ == '__main__':
    if sys.platform.startswith('linux'):
        import resource
        ceiling = 384*MIB
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS,(ceiling if hard==resource.RLIM_INFINITY else min(ceiling,hard),hard))
    try:
        raw = sys.stdin.buffer.read(5*MIB+1)
        if len(raw)>5*MIB: raise _limit()
        if sys.argv[1]==PDF:
            pages = _pdf_pages(raw); output = {'text':'\n\n'.join(p['text'] for p in pages),'pages':pages}
        elif sys.argv[1]==DOCX: output = {'text':_docx_text(raw)}
        else: raise ValueError('type')
    except StudyError as err: output={'error':[err.status,err.code,str(err)]}
    except Exception: output={'error':[422,'DOCUMENT_CONTENT','无法解析文档，请检查格式、完整性或密码保护。']}
    sys.stdout.buffer.write(json.dumps(output).encode('ascii'))
