"""精读题目接入既有题库 · 独立单元测试。

覆盖 study_reader.attach_question_analysis 与 dispatch 的题库挂引用行为：
唯一匹配、多匹配不返回、开放题无引用、不可见原题不返回、私有材料不入题库、
题库答案门控（默认遮蔽 / reveal 谓词揭晓 / 教师恒可揭晓）、
P2-3 幂等键掺材料哈希、P2-11 存储损坏防护。
权限/会话信息由调用方显式传 visibility / reveal_answer 谓词，本模块不重查会话。
"""
import base64
import json
import sqlite3
import threading
import unittest
from unittest.mock import patch

import study_reader as reader

BANK_DDL = '''CREATE TABLE question (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kp_id TEXT,
  stem TEXT NOT NULL, options_json TEXT NOT NULL,
  answer TEXT NOT NULL, analysis TEXT NOT NULL, difficulty TEXT)'''

SUBMIT_DDL = '''CREATE TABLE submit_record (
  submit_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  qid TEXT NOT NULL, answer TEXT NOT NULL, idempotency_key TEXT NOT NULL,
  attempt_id TEXT, request_payload TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))'''

STEM = '下列各项完整概括『实践对认识的决定作用』的是：'
OPTIONS = ["认识先于实践，是实践的前提", "实践是认识的来源、动力、目的和检验标准",
           "感性认识是认识的终点", "认识对实践没有反作用"]
ANSWER = 'B'
ANALYSIS = '实践决定认识，是认识的来源、发展动力、检验标准和最终目的；正确认识又反作用于实践。'


def seed_question(db, qid='qh-q01', tenant='t-org', stem=STEM,
                  options=None, answer=ANSWER, analysis=ANALYSIS):
    options = OPTIONS if options is None else options
    db.execute(
        "INSERT INTO question VALUES (?,?,?,?,?,?,?,?)",
        (qid, tenant, 'kp-qh-01', stem, json.dumps(options, ensure_ascii=False),
         answer, analysis, '中等'))


class QuestionLinkTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.execute(BANK_DDL)
        self.db.execute(SUBMIT_DDL)       # 答案门控谓词（server 侧）依赖 submit_record
        reader.ensure_tables(self.db)   # study_material 表（私有材料落库）
        self.db.commit()
        self.lock = threading.RLock()
        self.ctx = {'tenant_id': 't-org', 'user_id': 'u-reader'}

    def analyze(self, text, ctx=None, visibility=None, reveal=None, seen=None):
        """走完整 dispatch('POST','analyze')：模型固定返回题干转录，验证题库挂引用。"""
        def model(*args, **kwargs):
            if seen is not None:
                seen.append(kwargs.get('crid'))
            return {'text': json.dumps({'title': '题目精析', 'text': text,
                                        'summary': '条件与解法', 'concepts': ['实践与认识']},
                                       ensure_ascii=False)}
        payload = {'mode': 'question', 'mime': 'text/plain', 'name': '练习.txt',
                   'content': base64.b64encode(text.encode()).decode(), 'web': False}
        with patch.object(reader.llm_gateway, 'load_config',
                          return_value={'LLM_MODE': 'live', 'LLM_API_KEY': 'fixture'}):
            return reader.dispatch(self.db, self.lock, model, ctx or self.ctx,
                                   'POST', 'analyze', {}, payload,
                                   question_visibility=visibility,
                                   question_reveal_answer=reveal)

    # ===== 既有行为：唯一匹配 / 多匹配 / 开放题 / 不可见 / 零命中 / 不回写 =====

    # 1) 唯一原题：沿用题库选项并标来源；显式遮蔽谓词下【不】下发 answer/analysis（P1-1）
    def test_unique_match_returns_bank_options_with_masked_answer(self):
        seed_question(self.db)
        # 未交卷学生的门控谓词（复刻 server.py：submit_record 无记录 → False）
        def reveal(row, db=self.db, lock=self.lock, ctx=self.ctx):
            with lock:
                got = db.execute(
                    'SELECT 1 FROM submit_record WHERE tenant_id=? AND user_id=? AND qid=?',
                    (ctx['tenant_id'], ctx['user_id'], row['id'])).fetchone()
            return got is not None
        item = self.analyze(STEM, reveal=reveal)
        ref = item['question_reference']
        self.assertTrue(ref['matched'])
        self.assertEqual(ref['question_id'], 'qh-q01')
        self.assertEqual(ref['options'], OPTIONS)
        self.assertEqual(ref['source'], 'question_bank')
        self.assertEqual(ref['kp_id'], 'kp-qh-01')
        self.assertFalse(ref['answer_revealed'])
        self.assertIsNone(ref['answer'])
        self.assertIsNone(ref['analysis'])

    # 题干嵌在更长正文里（归一化后含于 text）也算唯一命中
    def test_stem_inside_longer_text_still_unique(self):
        seed_question(self.db)
        item = self.analyze('某题：' + STEM + ' 请作答。\n' + STEM)
        self.assertTrue(item['question_reference']['matched'])

    # 2) 多匹配（歧义）不返回：同租户两道同题干原题，绝不挑最像的
    def test_multiple_matches_return_no_reference(self):
        seed_question(self.db, qid='q-a')
        seed_question(self.db, qid='q-b')
        item = self.analyze(STEM)
        self.assertNotIn('question_reference', item)

    # 3) 开放题（无选项/选项损坏）不编造选项，不返回引用
    def test_open_question_without_options_gets_no_reference(self):
        seed_question(self.db, options=[])
        item = self.analyze(STEM)
        self.assertNotIn('question_reference', item)

    def test_corrupt_options_json_gets_no_reference(self):
        self.db.execute("INSERT INTO question VALUES (?,?,?,?,?,?,?,?)",
                        ('q-bad', 't-org', None, STEM, '{broken json',
                         'B', '解析', '中等'))
        self.db.commit()
        item = self.analyze(STEM)
        self.assertNotIn('question_reference', item)

    # 4) 跨租户原题不可见：只按当前租户匹配
    def test_other_tenant_question_not_matched(self):
        seed_question(self.db, tenant='t-other')
        item = self.analyze(STEM)
        self.assertNotIn('question_reference', item)

    # 同租户但当前用户不可见（visibility 谓词判 False，如教师未发布、考试未交卷）
    def test_same_tenant_invisible_question_not_returned(self):
        seed_question(self.db, qid='q-hidden')
        item = self.analyze(STEM, visibility=lambda row: False)
        self.assertNotIn('question_reference', item)

    # 零命中
    def test_no_match_returns_nothing(self):
        seed_question(self.db, qid='q-1', stem='完全不同的另一道题目：')
        item = self.analyze(STEM)
        self.assertNotIn('question_reference', item)

    # 5) 私有材料不入题库：analyze 后 question 表行数不变，材料只进 study_material
    def test_private_material_never_written_back_to_bank(self):
        seed_question(self.db)
        before = self.db.execute('SELECT count(*) FROM question').fetchone()[0]
        self.analyze(STEM)
        after = self.db.execute('SELECT count(*) FROM question').fetchone()[0]
        self.assertEqual(before, after)
        self.assertEqual(
            self.db.execute('SELECT count(*) FROM study_material').fetchone()[0], 1)

    # reading 模式不触发题库匹配
    def test_reading_mode_skips_question_bank(self):
        seed_question(self.db)
        def model(*args, **kwargs):
            return {'text': json.dumps({'title': '文章', 'text': STEM, 'summary': '主张'},
                                       ensure_ascii=False)}
        payload = {'mode': 'reading', 'mime': 'text/plain', 'name': '讲义.txt',
                   'content': base64.b64encode(STEM.encode()).decode()}
        with patch.object(reader.llm_gateway, 'load_config',
                          return_value={'LLM_MODE': 'live', 'LLM_API_KEY': 'fixture'}):
            item = reader.dispatch(self.db, self.lock, model, self.ctx,
                                   'POST', 'analyze', {}, payload)
        self.assertNotIn('question_reference', item)

    # ===== P1-1：题库答案门控（reveal_answer 谓词） =====

    # 未交卷学生：取不到答案与解析（遮蔽态）
    def test_student_before_submit_gets_masked_answer(self):
        seed_question(self.db)
        # reveal 谓词复刻 server.py 逻辑：submit_record 无该用户该题记录 → 不揭晓
        def reveal(row, ctx=self.ctx, db=self.db, lock=self.lock):
            with lock:
                got = db.execute(
                    'SELECT 1 FROM submit_record WHERE tenant_id=? AND user_id=? AND qid=?',
                    (ctx['tenant_id'], ctx['user_id'], row['id'])).fetchone()
            return got is not None
        item = self.analyze(STEM, reveal=reveal)
        ref = item['question_reference']
        self.assertFalse(ref['answer_revealed'])
        self.assertIsNone(ref['answer'])
        self.assertIsNone(ref['analysis'])

    # 交卷后（submit_record 有记录）：学生可取答案与解析
    def test_student_after_submit_gets_answer_and_analysis(self):
        seed_question(self.db)
        self.db.execute(
            "INSERT INTO submit_record (submit_id,tenant_id,user_id,qid,answer,"
            "idempotency_key,attempt_id,request_payload) VALUES (?,?,?,?,?,?,?,?)",
            ('sub-1', 't-org', 'u-reader', 'qh-q01', '"B"', 'practice:qh-q01:att-1',
             'att-1', '{"qid":"qh-q01","answer":"B"}'))
        self.db.commit()
        def reveal(row, ctx=self.ctx, db=self.db, lock=self.lock):
            with lock:
                got = db.execute(
                    'SELECT 1 FROM submit_record WHERE tenant_id=? AND user_id=? AND qid=?',
                    (ctx['tenant_id'], ctx['user_id'], row['id'])).fetchone()
            return got is not None
        item = self.analyze(STEM, reveal=reveal)
        ref = item['question_reference']
        self.assertTrue(ref['answer_revealed'])
        self.assertEqual(ref['answer'], ANSWER)
        self.assertEqual(ref['analysis'], ANALYSIS)

    # 教师/机构身份：恒可揭晓（组卷核对答案口径）
    def test_teacher_role_always_revealed(self):
        seed_question(self.db)
        teacher = {'tenant_id': 't-org', 'user_id': 'u-teacher', 'role': 'teacher'}
        def reveal(row, ctx=teacher):
            return ctx.get('role') in ('teacher', 'org_trial')
        item = self.analyze(STEM, ctx=teacher, reveal=reveal)
        ref = item['question_reference']
        self.assertTrue(ref['answer_revealed'])
        self.assertEqual(ref['answer'], ANSWER)

    # reveal 谓词缺省（None）：fail-closed——遮蔽答案。复审裁决：缺省放行会让
    # 未来新调用方漏传谓词时静默泄露全部题库答案，缺省必须与判 False 同为遮蔽；
    # 需要看答案的调用方（HTTP 层）必须显式传谓词。
    def test_reveal_none_fails_closed(self):
        seed_question(self.db)
        item = self.analyze(STEM, reveal=None)
        ref = item['question_reference']
        self.assertFalse(ref['answer_revealed'])
        self.assertIsNone(ref['answer'])
        self.assertIsNone(ref['analysis'])
        # 题面照给：遮蔽答案不遮蔽题干/选项（可继续做题，只是看不到答案）。
        self.assertEqual(ref['options'], OPTIONS)

    # ===== P2-3：幂等键掺材料哈希 =====

    # 同一材料两次 analyze：模型收到的 crid 相同（幂等键同 → billing 重放不二次扣）
    def test_same_material_yields_same_crid(self):
        seed_question(self.db)
        seen = []
        self.analyze(STEM, seen=seen)
        self.analyze(STEM, seen=seen)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        self.assertTrue(seen[0].startswith('study-'))

    # 不同材料：crid 不同
    def test_different_material_yields_different_crid(self):
        seed_question(self.db)
        seen = []
        self.analyze(STEM, seen=seen)
        self.analyze('另一份完全不同的材料内容，题干不同。', seen=seen)
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0], seen[1])

    # ===== P2-11：存储损坏防护 =====

    def test_corrupt_material_row_returns_structured_502(self):
        self.db.execute(
            "INSERT INTO study_material VALUES (?,?,?,?,?,?,?)",
            ('m-bad', 't-org', 'u-reader', '2026-01-01T00:00:00Z', 1,
             'not-json{{{', '{"name":"x","mime":"text/plain","content":"eA=="}'))
        self.db.commit()
        with self.assertRaises(reader.StudyError) as exc:
            reader.dispatch(self.db, self.lock, None, self.ctx, 'GET', 'material',
                            {'id': ['m-bad']}, {})
        self.assertEqual(exc.exception.status, 502)
        self.assertEqual(exc.exception.code, 'STORE_CORRUPT')

    def test_corrupt_archive_row_is_skipped_not_crash(self):
        self.db.execute(
            "INSERT INTO study_material VALUES (?,?,?,?,?,?,?)",
            ('m-ok', 't-org', 'u-reader', '2026-01-01T00:00:00Z', 1,
             json.dumps({'id': 'm-ok', 'title': '好的', 'text': 'x', 'summary': 's',
                         'concepts': [], 'created_at': '2026-01-01T00:00:00Z',
                         'mime': 'text/plain', 'mode': 'question'}, ensure_ascii=False),
             '{"name":"x","mime":"text/plain","content":"eA=="}'))
        self.db.execute(
            "INSERT INTO study_material VALUES (?,?,?,?,?,?,?)",
            ('m-bad', 't-org', 'u-reader', '2026-01-02T00:00:00Z', 1,
             'not-json{{{', '{"name":"x","mime":"text/plain","content":"eA=="}'))
        self.db.commit()
        out = reader.dispatch(self.db, self.lock, None, self.ctx, 'GET', 'archive', {}, {})
        self.assertEqual([i['id'] for i in out['items']], ['m-ok'])

    def test_corrupt_original_returns_structured_502(self):
        ok_result = json.dumps({'id': 'm-x', 'title': 't', 'text': 'x', 'summary': 's',
                                'concepts': [], 'created_at': '2026-01-01T00:00:00Z',
                                'mime': 'text/plain', 'mode': 'question'}, ensure_ascii=False)
        self.db.execute(
            "INSERT INTO study_material VALUES (?,?,?,?,?,?,?)",
            ('m-x', 't-org', 'u-reader', '2026-01-01T00:00:00Z', 1, ok_result,
             'not-json{{{'))
        self.db.commit()
        with self.assertRaises(reader.StudyError) as exc:
            reader.dispatch(self.db, self.lock, None, self.ctx, 'GET', 'material',
                            {'id': ['m-x']}, {})
        self.assertEqual(exc.exception.status, 502)
        self.assertEqual(exc.exception.code, 'STORE_CORRUPT')


if __name__ == '__main__':
    unittest.main()
