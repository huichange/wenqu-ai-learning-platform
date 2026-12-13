"""运行：python backend/demo/test_study_reader_http.py -v，仅使用回环端口和临时库。"""
import base64
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


DEMO = Path(__file__).resolve().parent
PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4DwABAQEAsTj2FAAAAABJRU5ErkJggg=='
TEXT = '三角形的内角和为 180 度。'
QUOTE = '内角和'
QUESTION = '这里的内角和是多少？'
ANSWER = '材料中的“内角和”为 180 度。'
BOX = [0.1, 0.2, 0.3, 0.4]
ANALYSIS = {'title': '三角形', 'text': TEXT, 'summary': '图形的性质', 'concepts': [QUOTE],
            'annotations': [{'quote': QUOTE, 'kind': '重点', 'note': '角度关系', 'box': BOX}],
            'mindmap': [{'topic': '三角形', 'children': [QUOTE]}],
            'table': [{'key': QUOTE, 'value': '180 度'}],
            'practice': [{'question': QUESTION, 'answer': '180 度', 'explanation': TEXT}]}


class Provider(BaseHTTPRequestHandler):
    responses = []  # 可选：按调用序注入的固定响应（不设则走默认 ANALYSIS/ANSWER 分支）

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append((self.path, message))
        content = message['messages'][-1]['content']
        if Provider.responses:
            value = Provider.responses.pop(0)
        else:
            value = json.dumps(ANALYSIS, ensure_ascii=False) if isinstance(content, list) else ANSWER
        packet = json.dumps({'model': message['model'], 'choices': [{'message': {'content': value}}],
                             'usage': {'prompt_tokens': 20, 'completion_tokens': 25, 'total_tokens': 45}}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(packet)))
        self.end_headers()
        self.wfile.write(packet)

    def log_message(self, *args):
        pass


class GeminiProvider(BaseHTTPRequestHandler):
    """录制式 Gemini 原生网关 stub：只在本测试进程内，不连外网、不用真实密钥。"""

    calls = []

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append((self.path, message, dict(self.headers)))
        dumped = json.dumps(message, ensure_ascii=False)
        text = json.dumps(ANALYSIS, ensure_ascii=False) if '识别并精读' in dumped else '联调通过'
        packet = json.dumps({
            'candidates': [{
                'content': {'parts': [{'text': text}]},
                'finishReason': 'STOP',
            }],
            'usageMetadata': {
                'promptTokenCount': 20,
                'candidatesTokenCount': 25,
                'totalTokenCount': 45,
            },
            'modelVersion': message.get('model') or 'gemini-4-hydrogen',
        }, ensure_ascii=False).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(packet)))
        self.end_headers()
        self.wfile.write(packet)

    def log_message(self, *args):
        pass


# 子进程只负责选择系统分配的端口；HTTP 处理、数据库和模型网关均为产品实现。
BOOT = '''import server
srv = server.Server(('127.0.0.1', 0), server.DemoHandler)
server.init_db()
print('READY', srv.server_port, flush=True)
srv.serve_forever()
'''


@contextmanager
def backend(db, upstream, llm_mode='live', provider='fixture',
            base_suffix='/v1', model='deepseek-chat', extra_env=None):
    env = dict(os.environ, DEMO_DB=str(db), TRIAL_PERSIST='1', DEMO_SEED='1',
               LLM_API_KEY='fixture-only-local', LLM_MODE=llm_mode, LLM_PROVIDER=provider,
               LLM_BASE_URL=f'http://127.0.0.1:{upstream}{base_suffix}', LLM_MODEL=model,
               LLM_TIMEOUT_S='3', LLM_MAX_TOKENS='800', PYTHONIOENCODING='utf-8')
    env.update(extra_env or {})
    with subprocess.Popen([sys.executable, '-u', '-c', BOOT], cwd=DEMO, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding='utf-8') as proc:
        try:
            for line in proc.stdout:
                if line.startswith('READY '):
                    yield int(line.split()[1])
                    return
            raise RuntimeError('临时产品服务初始化失败')
        finally:
            proc.terminate()
            proc.wait(timeout=10)


class ReaderHTTP(unittest.TestCase):
    def request(self, method, path, token=None, body=None, status=200, error=None,
                headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            head = dict(headers or {})
            head['Content-Type'] = 'application/json'
            if token:
                head['Authorization'] = 'Bearer ' + token
            conn.request(method, '/api/' + path, json.dumps(body).encode() if body is not None else None, head)
            response = conn.getresponse()
            self.assertEqual(response.getheader('Content-Type').split(';')[0], 'application/json')
            result = json.load(response)
            self.assertEqual(response.status, status, (method, path, result))
            if error:
                self.assertEqual(result['error'], error)
            return result
        finally:
            conn.close()

    def login(self, username):
        return self.request('POST', 'login', body={'username': username, 'password': 'trial2026'})['token']

    def test_image_archive_followup_and_restart(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ThreadingHTTPServer(('127.0.0.1', 0), Provider) as stub:
            stub.calls = []
            thread = threading.Thread(target=stub.serve_forever, daemon=True)
            thread.start()
            try:
                db = Path(tmp) / 'reader-http-test.sqlite3'
                with backend(db, stub.server_port) as self.port:
                    self.assertEqual(self.request('GET', 'health')['db'], db.name)
                    self.request('GET', 'study/archive', status=401, error='UNAUTHORIZED')
                    token = self.login('stu-qihang-01')
                    material = {'mode': 'question', 'name': '练习页.png', 'mime': 'image/png', 'content': PNG, 'web': False}
                    item = self.request('POST', 'study/analyze', token, material)
                    ident = item['id']
                    self.assertEqual(item['text'], TEXT)
                    self.assertEqual(item['annotations'][0]['box'], BOX)
                    for k in ('concepts', 'mindmap', 'table', 'practice'):
                        self.assertEqual(item[k], ANALYSIS[k])
                    route, payload = stub.calls[0]
                    self.assertEqual(route, '/v1/chat/completions')
                    image = next(part for part in payload['messages'][-1]['content'] if part['type'] == 'image_url')
                    self.assertEqual(image['image_url']['url'], 'data:image/png;base64,' + PNG)
                    self.assertEqual(self.request('GET', 'study/archive', token)['items'], [])
                    for _ in range(2):
                        self.assertEqual(self.request('POST', 'study/archive', token, {'id': ident})['id'], ident)
                    self.assertEqual([row['id'] for row in self.request('GET', 'study/archive', token)['items']], [ident])
                    ask = {'id': ident, 'quote': QUOTE, 'question': QUESTION}
                    self.request('POST', 'study/ask', token, dict(ask, quote='原文没有的词'), 422, 'QUESTION')
                    self.assertEqual(self.request('POST', 'study/ask', token, ask)['answer'], ANSWER)
                    sent = json.loads(stub.calls[1][1]['messages'][-1]['content'])
                    self.assertEqual({k: sent[k] for k in ('text', 'quote', 'question')},
                                     {'text': TEXT, 'quote': QUOTE, 'question': QUESTION})
                    for username in ('teacher-qihang', 'stu-wendu-01'):
                        with self.subTest(username=username):
                            other = self.login(username)
                            self.assertEqual(self.request('GET', 'study/archive', other)['items'], [])
                            self.request('GET', 'study/material?id=' + ident, other, status=404, error='NOT_FOUND')
                            self.request('POST', 'study/archive', other, {'id': ident}, 404, 'NOT_FOUND')
                            self.request('POST', 'study/ask', other, ask, 404, 'NOT_FOUND')
                    self.assertEqual(len(stub.calls), 2)
                with backend(db, stub.server_port) as self.port:
                    token = self.login('stu-qihang-01')
                    archive = self.request('GET', 'study/archive', token)['items']
                    self.assertEqual([row['id'] for row in archive], [ident])
                    reread = self.request('GET', 'study/material?id=' + ident, token)
                    self.assertEqual(reread['original'], {k: material[k] for k in ('name', 'mime', 'content')})
                    self.assertEqual(reread['annotations'], item['annotations'])
                    self.assertEqual(len(stub.calls), 2)
            finally:
                stub.shutdown()
                thread.join(timeout=5)

    def test_question_bank_reference_returned_with_seed_question(self):
        """题目模式：上传题干原稿 → 命中种子题库唯一原题，返回 question_reference（来源=题库）。

        答案门控（P1-1）：学生未提交原题 → answer/analysis 遮蔽（answer_revealed=False）；
        学生通过 /api/practice/submit 交卷后 → 同材料重析可取答案与解析；教师 → 恒可揭晓。
        跨租户学生不得命中。
        """
        stem = '『真理的绝对性』是指：'
        options = ["真理可以脱离条件而永恒不变", "任何真理都包含不依赖于人的客观内容",
                   "真理与谬误没有界限", "真理不需要实践检验"]
        analysis = {"title": "真理", "text": stem, "summary": "绝对性与相对性",
                    "concepts": ["真理的绝对性"], "annotations": [],
                    "mindmap": [], "table": [], "practice": []}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ThreadingHTTPServer(('127.0.0.1', 0), Provider) as stub:
            stub.calls = []
            thread = threading.Thread(target=stub.serve_forever, daemon=True)
            thread.start()
            try:
                db = Path(tmp) / 'bank-reference.sqlite3'
                saved = Provider.responses
                analysis_json = json.dumps(analysis, ensure_ascii=False)
                material = {'mode': 'question', 'name': '真题.txt', 'mime': 'text/plain',
                            'content': base64.b64encode(stem.encode()).decode(), 'web': False}
                Provider.responses = [analysis_json, analysis_json, analysis_json,
                                      analysis_json, analysis_json]
                with backend(db, stub.server_port) as self.port:
                    # 学生未交卷：题面可取，答案与解析遮蔽
                    token = self.login('stu-qihang-01')
                    item = self.request('POST', 'study/analyze', token, material)
                    ref = item['question_reference']
                    self.assertTrue(ref['matched'])
                    self.assertEqual(ref['question_id'], 'qh-q02')
                    self.assertEqual(ref['stem'], stem)
                    self.assertEqual(ref['options'], options)
                    self.assertFalse(ref['answer_revealed'])
                    self.assertIsNone(ref['answer'])
                    self.assertIsNone(ref['analysis'])
                    self.assertEqual(ref['source'], 'question_bank')
                    # 学生交卷（practice/submit 幂等落库）后：同材料重析可取答案与解析
                    self.request('POST', 'practice/submit', token,
                                 {'qid': 'qh-q02', 'answer': 'B', 'attemptId': 'att-1'},
                                 headers={'Idempotency-Key': 'practice:qh-q02:att-1'})
                    item2 = self.request('POST', 'study/analyze', token, material)
                    ref2 = item2['question_reference']
                    self.assertTrue(ref2['answer_revealed'])
                    self.assertEqual(ref2['answer'], 'B')
                    self.assertIn('真理的绝对性', ref2['analysis'])
                    # 教师身份：恒可揭晓（组卷核对答案口径）
                    teacher = self.login('teacher-qihang')
                    item3 = self.request('POST', 'study/analyze', teacher, material)
                    ref3 = item3['question_reference']
                    self.assertTrue(ref3['answer_revealed'])
                    self.assertEqual(ref3['answer'], 'B')
                    # 跨租户学生上传同一题干：题库按租户隔离，不得命中 t-qihang 的题
                    other = self.login('stu-wendu-01')
                    item4 = self.request('POST', 'study/analyze', other, material)
                    self.assertNotIn('question_reference', item4)
                Provider.responses = saved
            finally:
                Provider.responses = []
                stub.shutdown()
                thread.join(timeout=5)

    def test_analyze_mock_degradation_is_compensated(self):
        """P1-2：网关 auto 降级 mock → analyze 503，且预扣积分已全额回补。

        环境用 LLM_MODE=auto + LLM_BASE_URL 指向【拒绝连接】的端口：live 调用
        network 类失败 → 网关降级 MOCK（mock:true，llm_gateway.py _FALLBACK_KINDS）。
        _ai_run 的 reject_mock 开关在结算前 compensate 并抛 503 MODEL_UNAVAILABLE
        ——客户没拿到内容也不被扣费（净扣为 0）；修复前 settle(success=True)
        先落账，study_reader 再 503，积分被白扣。
        """
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / 'mock-compensate.sqlite3'
            dead_port = 1  # 1 端口基本必拒连（无监听），触发 network 降级
            with backend(db, dead_port, llm_mode='auto') as self.port:
                token = self.login('stu-qihang-01')
                quota_before = self.request('GET', 'billing/quota', token)['quota']
                free_before = int(quota_before['free_left'])
                points_before = int(quota_before['points_balance'])
                material = {'mode': 'question', 'name': '真题.txt', 'mime': 'text/plain',
                            'content': base64.b64encode('『真理的绝对性』是指：'.encode()).decode(),
                            'web': False}
                self.request('POST', 'study/analyze', token, material,
                             status=503, error='MODEL_UNAVAILABLE')
                quota_after = self.request('GET', 'billing/quota', token)['quota']
                self.assertEqual(int(quota_after['free_left']), free_before)
                self.assertEqual(int(quota_after['points_balance']), points_before)
                # 复审遗留③：锁死「结算前补偿」而非「settle 后回滚」——前者只写
                # compensate 行（reason=LLM_MOCK_REJECTED），后者会先落 charge 行
                # 再补偿。quota 终态两者相同，必须查流水才能区分。
                usage = self.request('GET', 'billing/usage?limit=50', token)['items']
                self.assertTrue(any(
                    i['event_type'] == 'compensate' and 'LLM_MOCK_REJECTED' in (i.get('note') or '')
                    for i in usage), 'reject_mock 应写一条 LLM_MOCK_REJECTED 补偿流水')
                self.assertFalse(any(
                    i['event_type'] == 'charge' for i in usage),
                    '被拒收的 mock 调用绝不能留下 charge 成功结算行（settle 后回滚的回归信号）')


    def test_gemini_native_contract_for_ai_and_study_endpoints(self):
        """Gemini 原生 generateContent 跨 /api/ai/* 与 /api/study/* 的真实后端联调。

        上游是录制式 stub：不走外网、不读真实密钥，但请求路径、鉴权头、inline_data
        与 thinking 预算全部来自产品代码，可防止"单测通过但后端没接线"。
        """
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ThreadingHTTPServer(
                ('127.0.0.1', 0), GeminiProvider) as stub:
            stub.calls = []
            thread = threading.Thread(target=stub.serve_forever, daemon=True)
            thread.start()
            try:
                db = Path(tmp) / 'gemini-contract.sqlite3'
                with backend(db, stub.server_port, provider='gemini',
                             base_suffix='/v1beta', model='gemini-4-hydrogen') as self.port:
                    self.assertTrue(self.request('GET', 'ai/health')['ok'])
                    token = self.login('stu-qihang-01')
                    caps = self.request('GET', 'ai/capabilities', token)
                    self.assertTrue(any(c['id'] == 'companion' for c in caps['capabilities']))

                    chat_body = {'prompt': '请回答联调通过', 'client_request_id': 'gemini-chat-1'}
                    chat = self.request('POST', 'ai/chat', token, chat_body)
                    self.assertEqual(chat['text'], '联调通过')
                    self.assertFalse(chat['mock'])
                    replay = self.request('POST', 'ai/chat', token, chat_body)
                    self.assertTrue(replay.get('replay'))
                    self.assertEqual(replay['text'], '联调通过')

                    invoke = self.request('POST', 'ai/invoke', token, {
                        'capability': 'companion',
                        'payload': {'question': '我们联调了吗？', 'context': 'Gemini 4'},
                        'client_request_id': 'gemini-invoke-1',
                    })
                    self.assertEqual(invoke['capability'], 'companion')
                    self.assertEqual(invoke['text'], '联调通过')

                    item = self.request('POST', 'study/analyze', token, {
                        'mode': 'question', 'name': '书页.png', 'mime': 'image/png',
                        'content': PNG, 'web': False,
                    })
                    self.assertEqual(item['text'], TEXT)
                    self.assertEqual(item['mime'], 'image/png')
                    self.assertEqual(len(stub.calls), 3)  # 重放不产生第二次模型调用

                    for path, _, headers in stub.calls:
                        self.assertEqual(
                            path, '/v1beta/models/gemini-4-hydrogen:generateContent')
                        keys = [v for k, v in headers.items() if k.lower() == 'x-goog-api-key']
                        self.assertEqual(keys, ['fixture-only-local'])
                        self.assertFalse(any(k.lower() == 'authorization' for k in headers))

                    analyze_body = next(
                        msg for _, msg, _ in stub.calls
                        if '识别并精读' in json.dumps(msg, ensure_ascii=False))
                    parts = analyze_body['contents'][0]['parts']
                    inline = next(p['inline_data'] for p in parts if 'inline_data' in p)
                    self.assertEqual(inline['mime_type'], 'image/png')
                    self.assertEqual(inline['data'], PNG)
                    gen = analyze_body['generationConfig']
                    self.assertEqual(gen['thinkingConfig']['thinkingBudget'], 8192)
                    self.assertGreaterEqual(gen['maxOutputTokens'], 9216)
            finally:
                stub.shutdown()
                thread.join(timeout=5)

    def test_study_analyze_rejects_oversized_body_before_parsing(self):
        """7MB 上限在 _read_body 解析前生效，且不会把大请求送给模型。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ThreadingHTTPServer(
                ('127.0.0.1', 0), Provider) as stub:
            stub.calls = []
            thread = threading.Thread(target=stub.serve_forever, daemon=True)
            thread.start()
            try:
                db = Path(tmp) / 'oversize.sqlite3'
                with backend(db, stub.server_port) as self.port:
                    token = self.login('stu-qihang-01')
                    self.request('POST', 'study/analyze', token, {
                        'mode': 'question', 'name': '超大文件.txt', 'mime': 'text/plain',
                        'content': 'A' * 7_100_000, 'web': False,
                    }, status=413, error='SIZE')
                    self.assertEqual(stub.calls, [])
            finally:
                stub.shutdown()
                thread.join(timeout=5)

    def test_session_secret_source_is_auditable(self):
        """Gemini4 复核修复：health 暴露 secret_source/demo_auth，
        强 SESSION_SECRET 注入后切到 env 模式、指纹随之改变；默认演示态明确标注。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ThreadingHTTPServer(
                ('127.0.0.1', 0), Provider) as stub:
            thread = threading.Thread(target=stub.serve_forever, daemon=True)
            thread.start()
            try:
                # v4.75：该 helper 带 TRIAL_PERSIST=1，承载真实注册用户，
                # 无 SESSION_SECRET 时也必须走本地持久化强密钥，不得用公开常量。
                with backend(Path(tmp) / 'demo-secret.sqlite3', stub.server_port) as self.port:
                    h = self.request('GET', 'health')
                    self.assertEqual(h['secret_source'], 'local-persisted')
                    self.assertFalse(h['demo_auth'])
                    demo_fp = h['secret_fp']
                # 注入强密钥 → env 模式、指纹变化、demo_auth=false
                strong = 'x' * 48
                with backend(Path(tmp) / 'env-secret.sqlite3', stub.server_port,
                             extra_env={'SESSION_SECRET': strong}) as self.port:
                    h2 = self.request('GET', 'health')
                    self.assertEqual(h2['secret_source'], 'env')
                    self.assertFalse(h2['demo_auth'])
                    self.assertNotEqual(h2['secret_fp'], demo_fp)
            finally:
                stub.shutdown()
                thread.join(timeout=5)

    def test_materials_upload_contract(self):
        """远端 ea62734 新增 /api/materials/upload：解析正文入库、不落盘，
        权限 / 类型白名单 / 6MB 上限 / 空正文拒绝全部按契约返回统一 JSON。"""
        import io
        import zipfile

        def docx_b64(text):
            buf = io.BytesIO()
            xml = ('<?xml version="1.0" encoding="UTF-8"?>'
                   '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   '<w:body><w:p><w:r><w:t>' + text + '</w:t></w:r></w:p></w:body></w:document>')
            with zipfile.ZipFile(buf, 'w') as z:
                z.writestr('word/document.xml', xml)
            return base64.b64encode(buf.getvalue()).decode('ascii')

        txt = '三角形内角和为180度，这是初中几何的重要性质与解题思路。'
        docx_text = '意识对物质具有能动反作用，这是马克思主义哲学的基本原理。'
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ThreadingHTTPServer(
                ('127.0.0.1', 0), Provider) as stub:
            thread = threading.Thread(target=stub.serve_forever, daemon=True)
            thread.start()
            try:
                db = Path(tmp) / 'upload.sqlite3'
                with backend(db, stub.server_port) as self.port:
                    teacher = self.login('teacher-qihang')
                    student = self.login('stu-qihang-01')

                    # 1) TXT 上传：解析正文入库，返回 source_file 元数据
                    res = self.request('POST', 'materials/upload', teacher, {
                        'filename': 'note.txt',
                        'content_b64': base64.b64encode(txt.encode('utf-8')).decode('ascii'),
                        'title': '几何笔记',
                    }, status=201)
                    self.assertEqual(res['material']['title'], '几何笔记')
                    self.assertEqual(res['material']['body_len'], len(txt))
                    self.assertEqual(res['source_file']['ext'], '.txt')
                    self.assertFalse(res['source_file']['truncated'])

                    # 2) DOCX 上传：标准库解析 word/document.xml
                    res2 = self.request('POST', 'materials/upload', teacher, {
                        'filename': 'philosophy.docx', 'content_b64': docx_b64(docx_text),
                    }, status=201)
                    self.assertEqual(res2['source_file']['chars'], len(docx_text))
                    self.assertEqual(res2['material']['title'], 'philosophy')

                    # 3) 机构学员无权上传
                    self.request('POST', 'materials/upload', student, {
                        'filename': 'x.txt',
                        'content_b64': base64.b64encode(txt.encode()).decode('ascii'),
                    }, status=403, error='FORBIDDEN')

                    # 4) 类型白名单
                    self.request('POST', 'materials/upload', teacher, {
                        'filename': 'x.exe',
                        'content_b64': base64.b64encode(txt.encode()).decode('ascii'),
                    }, status=400, error='INVALID_ARGUMENT')

                    # 5) 空正文 / 扫描件不足 20 字拒绝
                    self.request('POST', 'materials/upload', teacher, {
                        'filename': 'short.txt',
                        'content_b64': base64.b64encode('太短'.encode()).decode('ascii'),
                    }, status=400, error='PARSE_FAILED')

                    # 6) 超过 6MB 返回 413 FILE_TOO_LARGE
                    big = base64.b64encode(b'A' * (6 * 1024 * 1024 + 1)).decode('ascii')
                    self.request('POST', 'materials/upload', teacher, {
                        'filename': 'big.txt', 'content_b64': big,
                    }, status=413, error='FILE_TOO_LARGE')
            finally:
                stub.shutdown()
                thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
