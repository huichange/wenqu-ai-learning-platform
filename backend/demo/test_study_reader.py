import base64
import json
import sqlite3
import threading
import unittest
from unittest.mock import patch
import study_reader as reader

class MaterialFlow(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:'); self.addCleanup(self.db.close)
        reader.ensure_tables(self.db); self.lock=threading.RLock()
        self.owner={'tenant_id':'org','user_id':'learner'}
        self.source='光合作用将光能转化为化学能。'
        self.payload={'mode':'reading','mime':'text/plain','name':'生物笔记.txt','content':base64.b64encode(self.source.encode()).decode()}
    def api(self,method,action,body=None,query=None,ctx=None):
        def model(*args,**kwargs):
            return {'text':json.dumps({'title':'光合作用','text':self.source,'summary':'能量转换','concepts':['光合作用'],'annotations':[{'kind':'重点','quote':'光能','note':'能量来源'},{'kind':'重点','quote':'不存在','note':'不可引用'}]})}
        return reader.dispatch(self.db,self.lock,model,ctx or self.owner,method,action,query or {},body or {})
    @patch.object(reader.llm_gateway,'load_config',return_value={'LLM_MODE':'live','LLM_API_KEY':'fixture'})
    def test_original_manual_archive_and_isolation(self,_):
        item=self.api('POST','analyze',self.payload); ident=item['id']; self.assertEqual(len(item['annotations']),1)
        self.assertFalse(self.api('GET','archive')['items']); self.api('POST','archive',{'id':ident}); self.assertEqual(self.api('GET','archive')['items'][0]['id'],ident)
        self.assertEqual(self.api('GET','material',query={'id':[ident]})['original']['content'],self.payload['content'])
        for ctx in ({'tenant_id':'other','user_id':'learner'},{'tenant_id':'org','user_id':'peer'}):
            for method,action in [('GET','material'),('POST','ask'),('POST','archive')]:
                with self.assertRaises(reader.StudyError) as exc: self.api(method,action,{'id':ident},{'id':[ident]},ctx)
                self.assertEqual(exc.exception.status,404)
    @patch.object(reader.llm_gateway,'load_config',return_value={'LLM_MODE':'mock','LLM_API_KEY':''})
    def test_no_fabricated_analysis(self,_):
        with self.assertRaises(reader.StudyError) as exc: self.api('POST','analyze',self.payload)
        self.assertEqual(exc.exception.status,503); self.assertEqual(self.db.execute('SELECT count(*) FROM study_material').fetchone()[0],0)
    def test_image_usage_fallback_does_not_tokenize_original_file(self):
        def estimate(size):
            content = [{'type':'text','text':'识别题目条件'},
                       {'type':'image_url','image_url':{'url':'data:image/png;base64,'+'A'*size}}]
            prompt = reader.llm_gateway._prompt_text([{'role':'user','content':content}])
            return reader.llm_gateway._resolve_usage({}, prompt, '已识别')['prompt_tokens']
        self.assertEqual(estimate(40), estimate(400000))

    def test_mislabeled_image(self):
        with self.assertRaises(reader.StudyError) as exc: self.api('POST','analyze',dict(self.payload,mime='image/jpeg'))
        self.assertEqual(exc.exception.status,422)
