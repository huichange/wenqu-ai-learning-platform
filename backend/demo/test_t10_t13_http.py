# -*- coding: utf-8 -*-
"""T10–T13 补齐链路的 HTTP 端到端契约测试（录制式 Gemini stub，零真实密钥）。

运行：PYTHONPATH=backend/demo python -m unittest backend.demo.test_t10_t13_http -v
覆盖：
  - GET  /api/methods/rules        T12 规则库清单
  - POST /api/methods/apply        T12 按规则解析 + 依据角度 + 要点汇记（规则输出）
  - POST /api/video/ask            T10 视频定位问答三段式 + 全网来源 + 规则输出
  - POST /api/video/transcribe     T11 讲稿转文本入库（可检索）
  - POST /api/image/process        T13 Gemini 视觉三模式
  - 鉴权：未登录 401；tenant 只来自 ctx（body 伪造 tenant_id 无效）
  - fail-closed：stub 返回 mock 时不得把 mock 当真实回答
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path

DEMO = Path(__file__).resolve().parent

# Gemini 原生 stub：按请求内容返回可判定的文本，绝不连外网。
STUB = r'''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ASK = "【先拆解】按当前时间点定位到实践是认识的来源。\n【有依据】老师原话：实践是认识的来源（依据：实践）。\n【举个例子】实验室测得数据就是实践。"
TRANS = "[12:35] 实践是检验真理的唯一标准 → 考点：真理与检验标准\n[18:40] 不能说认识先于实践 → 易错：实践与认识关系\n【本节考点汇总】真理与检验标准、实践与认识关系。"
METHOD = "【核心概念】实践是认识的基础（依据：定义）。\n【知识脉络】来源→动力→标准→目的（依据：脉络）。\n【易错点】认识不能先于实践（依据：易错）。\n【要点汇记】实践决定认识，认识反作用于实践。"
VISION = "【识别原文】三角形内角和为180度。\n【要点】内角和固定（依据：图中文字）。\n【依据】图中明确写出180度。\n【要点汇记】三角形内角和恒为180度。"
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers['Content-Length'])).decode('utf-8')
        self.server.calls.append((self.path, raw))
        if '再看一遍图' in raw:
            text = "【识别原文】MOCK\n【要点汇记】MOCK"
        elif '角度' in raw and '学习资料' in raw:
            text = METHOD
        elif '讲稿片段' in raw:
            text = TRANS
        elif 'image' in raw or 'inline_data' in raw:
            text = VISION
        else:
            text = ASK
        packet = json.dumps({'candidates':[{'content':{'parts':[{'text':text}]},'finishReason':'STOP'}],
                             'usageMetadata':{'promptTokenCount':10,'candidatesTokenCount':20,'totalTokenCount':30},
                             'modelVersion':'gemini-4-hydrogen'}, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(packet)))
        self.end_headers(); self.wfile.write(packet)
    def log_message(self,*a): pass
srv = ThreadingHTTPServer(('127.0.0.1',0), H)
srv.calls = []
print('READY', srv.server_port, flush=True)
srv.serve_forever()
'''

BOOT = '''import server
srv = server.Server(('127.0.0.1', 0), server.DemoHandler)
server.init_db()
print('READY', srv.server_port, flush=True)
srv.serve_forever()
'''


@contextmanager
def running(db, upstream):
    env = dict(os.environ, DEMO_DB=str(db), TRIAL_PERSIST='1', DEMO_SEED='1',
               LLM_API_KEY='fixture-only-local', LLM_MODE='live', LLM_PROVIDER='gemini',
               LLM_BASE_URL=f'http://127.0.0.1:{upstream}/v1beta',
               LLM_MODEL='gemini-4-hydrogen', LLM_TIMEOUT_S='5', LLM_MAX_TOKENS='2000',
               PYTHONIOENCODING='utf-8')
    with subprocess.Popen([sys.executable, '-u', '-c', BOOT], cwd=DEMO, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding='utf-8') as proc:
        try:
            for line in proc.stdout:
                if line.startswith('READY '):
                    yield int(line.split()[1]); return
            raise RuntimeError('product boot failed')
        finally:
            proc.terminate()
            proc.wait(timeout=10)


@contextmanager
def stub():
    with subprocess.Popen([sys.executable, '-u', '-c', STUB],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding='utf-8') as proc:
        try:
            for line in proc.stdout:
                if line.startswith('READY '):
                    yield int(line.split()[1]); return
            raise RuntimeError('stub boot failed')
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def call(port, method, path, body=None, token=None):
    conn = HTTPConnection('127.0.0.1', port, timeout=15)
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    data = json.dumps(body or {}, ensure_ascii=False).encode()
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read().decode('utf-8')
    conn.close()
    try:
        obj = json.loads(raw)
    except ValueError:
        obj = {'raw': raw}
    return resp.status, obj


def login(port):
    # 种子账号统一口令 trial2026；teacher 角色才有资料写入权限（T11 入库需要）。
    st, obj = call(port, 'POST', '/api/login',
                   {'username': 'teacher-qihang', 'password': 'trial2026'})
    return obj.get('token')


class T10T13Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.stub_ctx = stub()
        cls.upstream = cls.stub_ctx.__enter__()
        cls.prod_ctx = running(Path(cls.tmp.name) / 't.db', cls.upstream)
        cls.port = cls.prod_ctx.__enter__()
        cls.token = login(cls.port)

    @classmethod
    def tearDownClass(cls):
        cls.prod_ctx.__exit__(None, None, None)
        cls.stub_ctx.__exit__(None, None, None)
        cls.tmp.cleanup()

    def test_01_auth_required(self):
        st, obj = call(self.port, 'GET', '/api/methods/rules')
        self.assertIn(st, (401, 403))

    def test_02_methods_rules(self):
        st, obj = call(self.port, 'GET', '/api/methods/rules', token=self.token)
        self.assertEqual(st, 200)
        self.assertTrue(obj['ok'])
        self.assertGreaterEqual(obj['count'], 5)
        self.assertTrue(all('angles' in r and 'checklist' in r for r in obj['rules']))

    def test_03_methods_apply_rule_output(self):
        st, obj = call(self.port, 'POST', '/api/methods/apply',
                       {'material': '实践是认识的来源、动力、检验标准和目的。认识对实践有反作用。',
                        'focus': '重点看检验标准'}, token=self.token)
        self.assertEqual(st, 200, obj)
        s = obj['structured']
        self.assertGreaterEqual(len(s['angles']), 2)
        self.assertTrue(s['summary'])
        self.assertIn('依据', obj['text'])
        self.assertTrue(obj['grounding']['grounded'])
        self.assertTrue(any(r.startswith('T12') for r in obj['rules']['applied']))

    def test_04_video_ask_three_parts_and_web(self):
        st, obj = call(self.port, 'POST', '/api/video/ask',
                       {'video': '马原 · 第3讲 实践与认识', 'sec': 755,
                        'question': '这里是考点吗？怎么用在题里？',
                        'include_web': True, 'kps': [
                            {'kp': '真理与检验标准', 'tags': ['考点'],
                             'ts': ['12:35'],
                             'evidence': ['实践是检验真理的唯一标准——这是考点']}
                        ]}, token=self.token)
        self.assertEqual(st, 200, obj)
        a = obj['answer']
        self.assertTrue(a['breakdown'] and a['evidence'] and a['example'])
        self.assertFalse(obj['mock'])
        self.assertTrue(any(r.startswith('T10') for r in obj['rules']['applied']))
        self.assertIn('grounding', obj)

    def test_05_video_ask_web_status_off_by_default(self):
        st, obj = call(self.port, 'POST', '/api/video/ask',
                       {'question': '实践是什么？', 'include_web': False},
                       token=self.token)
        self.assertEqual(st, 200, obj)
        self.assertEqual(obj['web'], 'disabled')
        self.assertFalse(obj['external_query_sent'])

    def test_06_transcribe_persists_material(self):
        st, obj = call(self.port, 'POST', '/api/video/transcribe',
                       {'video': '马原 · 第3讲 实践与认识',
                        'transcript': [{'ts': '12:35', 'text': '实践是检验真理的唯一标准——这是考点'}],
                        'idea': '我理解实践决定认识'}, token=self.token)
        self.assertEqual(st, 200, obj)
        self.assertTrue(obj['material_id'])
        self.assertIn('[12:35]', obj['text'])
        st2, lst = call(self.port, 'GET', '/api/materials', token=self.token)
        self.assertEqual(st2, 200)
        titles = [m.get('title', '') for m in lst.get('materials', [])]
        self.assertTrue(any('讲稿转写' in t for t in titles), titles)

    def test_07_image_process_modes(self):
        png = ('data:image/png;base64,'
               'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4DwABAQEAsTj2FAAAAABJRU5ErkJggg==')
        for mode in ('ocr', 'solve', 'annotate'):
            st, obj = call(self.port, 'POST', '/api/image/process',
                           {'image': png, 'mode': mode, 'question': '识别图中文字'},
                           token=self.token)
            self.assertEqual(st, 200, obj)
            self.assertTrue(obj['result']['recognized'])
            self.assertTrue(any(r.startswith('T13') for r in obj['rules']['applied']))

    def test_08_image_process_rejects_bad_data_url(self):
        st, obj = call(self.port, 'POST', '/api/image/process',
                       {'image': 'not-a-data-url', 'mode': 'ocr'}, token=self.token)
        self.assertEqual(st, 400)

    def test_09_forged_tenant_ignored(self):
        st, obj = call(self.port, 'POST', '/api/methods/apply',
                       {'material': '实践是认识的基础。', 'tenant_id': 'foreign-tenant'},
                       token=self.token)
        self.assertEqual(st, 200, obj)
        self.assertNotIn('foreign-tenant', json.dumps(obj, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main()
