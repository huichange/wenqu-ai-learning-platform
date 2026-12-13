import base64
import io
import json
import sqlite3
import threading
import unittest
import zipfile
from unittest.mock import Mock, patch

import study_reader as reader

PDF = 'application/pdf'
DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'


def pdf(*pages):
    kids = ' '.join(f'{4+2*i} 0 R' for i in range(len(pages)))
    objs = ['<< /Type /Catalog /Pages 2 0 R >>', f'<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>', '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    for i, text in enumerate(pages):
        if text is None:
            stream = 'q 40 0 0 40 10 10 cm BI /W 1 /H 1 /CS /RGB /BPC 8 /F /ASCIIHexDecode ID AA6633> EI Q'
        else:
            stream = f'BT /F1 12 Tf 12 150 Td ({text}) Tj ET' if text else ''
        objs.extend([f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 220 200] /Resources << /Font << /F1 3 0 R >> >> /Contents {5+2*i} 0 R >>',f'<< /Length {len(stream)} >>\nstream\n{stream}\nendstream'])
    out = bytearray(b'%PDF-1.4\n'); offsets = []
    for i, obj in enumerate(objs,1):
        offsets.append(len(out)); out.extend(f'{i} 0 obj\n{obj}\nendobj\n'.encode())
    xref = len(out); out.extend(f'xref\n0 {len(objs)+1}\n0000000000 65535 f \n'.encode())
    for at in offsets: out.extend(f'{at:010d} 00000 n \n'.encode())
    out.extend(f'trailer\n<< /Size {len(objs)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode()); return bytes(out)


def docx(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml','<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr('word/document.xml',f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:tbl><w:tr><w:tc><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
    return buf.getvalue()


class DocumentFlow(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:'); self.addCleanup(self.db.close); reader.ensure_tables(self.db)
        self.lock = threading.RLock(); self.ctx = {'tenant_id':'org','user_id':'reader'}
        self.model = Mock(return_value={'text':json.dumps({'title':'解析','summary':'重点','text':'不应用模型转录覆盖原稿','annotations':[{'quote':'same','kind':'重点','note':'复现','page':2},{'quote':'beta','kind':'重点','note':'定位','page':99}]})})
        config = patch.object(reader.llm_gateway,'load_config',return_value={'LLM_MODE':'live','LLM_API_KEY':'fixture'}); config.start(); self.addCleanup(config.stop)

    def analyze(self,mime,raw):
        payload={'mode':'reading','mime':mime,'content':base64.b64encode(raw).decode()}
        return reader.dispatch(self.db,self.lock,self.model,self.ctx,'POST','analyze',{},payload)

    def test_pdf_pages_and_original_survive_roundtrip(self):
        raw=pdf('alpha same','beta same'); item=self.analyze(PDF,raw)
        read=reader.dispatch(self.db,self.lock,self.model,self.ctx,'GET','material',{'id':[item['id']]},{})
        self.assertEqual(base64.b64decode(read['original']['content']),raw)
        self.assertEqual([p['text'] for p in read['pages']],['alpha same','beta same'])
        self.assertEqual([a['page'] for a in read['annotations']],[2,2]); self.assertIn('beta',read['text'])

    def test_docx_extracts_table_text_without_inventing_page_numbers(self):
        raw=docx('beta'); item=self.analyze(DOCX,raw)
        self.assertEqual(item['text'],'beta'); self.assertNotIn('page',item['annotations'][0]); self.assertNotIn('pages',item)
        read=reader.dispatch(self.db,self.lock,self.model,self.ctx,'GET','material',{'id':[item['id']]},{})
        self.assertEqual(base64.b64decode(read['original']['content']),raw)

    def test_unreadable_pdf_pages_do_not_generate_partial_analysis(self):
        for pages in [(None,),('',),('alpha',None)]:
            with self.subTest(pages=pages),self.assertRaises(reader.StudyError) as e: self.analyze(PDF,pdf(*pages))
            self.assertEqual(e.exception.code,'PDF_NO_TEXT'); self.assertIn(str(len(pages)),str(e.exception))
        self.model.assert_not_called()

    def test_oversize_extracted_documents_and_wrong_types_fail_before_model(self):
        for mime,raw in [(DOCX,docx('a'*14001)),(DOCX,b'not a zip'),(PDF,b'not a pdf'),(PDF,pdf(*(['a']*31)))]:
            with self.subTest(mime=mime),self.assertRaises(reader.StudyError) as e: self.analyze(mime,raw)
            self.assertIn(e.exception.status,(413,422))
        self.model.assert_not_called(); self.assertEqual(self.db.execute('SELECT COUNT(*) FROM study_material').fetchone()[0],0)
