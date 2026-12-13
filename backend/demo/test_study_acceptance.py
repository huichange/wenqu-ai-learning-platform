"""GPT 验收阻断项的可复核证据测试：任务一教学融合 + 任务二关键词规则库。"""
import base64
import json
import sqlite3
import threading
import unittest
from unittest.mock import patch

import study_reader as reader
from study_pedagogy import build_pedagogy_prompt


class PedagogyIntegration(unittest.TestCase):
    """任务一：教学设计的上游思想确实进入 study_reader.generate 的 system prompt。"""

    def test_both_modes_build_distinct_pedagogy(self):
        q = build_pedagogy_prompt('question')
        r = build_pedagogy_prompt('reading')
        # 题目模式：背景/时间/条件/所求 + 回代检验
        for kw in ('背景', '时间', '条件', '回代检验'):
            self.assertIn(kw, q)
        # 阅读模式：主张/证据/适用范围 + 区分原文与解释
        for kw in ('主张', '证据', '适用范围', '原文与解释'):
            self.assertIn(kw, r)
        # 两种模式共用：同知识点变式 + 迁移题 + 反思问题（OpenMAIC 可借鉴思想）
        for p in (q, r):
            for kw in ('变式', '迁移题', '反思'):
                self.assertIn(kw, p)
        self.assertNotEqual(q, r)

    def test_generate_receives_pedagogy_in_system_prompt(self):
        captured = {}

        def fake_run(ctx, messages, **kwargs):
            captured['system'] = messages[0]['content']
            captured['kwargs'] = kwargs
            return {'text': '{}', 'mock': False}

        with patch.object(reader.llm_gateway, 'load_config',
                          return_value={'LLM_MODE': 'live', 'LLM_API_KEY': 'fixture'}):
            reader.generate(fake_run, {'tenant_id': 'o', 'user_id': 'u'},
                            'SCHEMA' + build_pedagogy_prompt('question'), '题目内容',
                            idem_suffix='acceptance')
        self.assertIn('变式', captured['system'])
        self.assertIn('迁移题', captured['system'])
        self.assertIn('反思', captured['system'])
        self.assertTrue(captured['kwargs']['reject_mock'])
        self.assertEqual(captured['kwargs']['crid'], 'study-acceptance')


class ReadingRules(unittest.TestCase):
    """任务二：数据库关键词识别规则可复核——输入词句 → 命中规则 → 产生标签/注意点。"""

    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        reader.ensure_tables(self.db)
        self.lock = threading.RLock()
        self.owner = {'tenant_id': 'org', 'user_id': 'learner'}

    def test_seeded_rules_hit_source_text(self):
        text = '定义：光合作用是核心概念。注意光能转化为化学能，因此需要检验。'
        hits = reader.match_reading_rules(self.db, text, ['光合作用'])
        kws = {h['keyword'] for h in hits}
        self.assertIn('定义', kws)
        self.assertIn('注意', kws)
        self.assertIn('因此', kws)
        for h in hits:
            self.assertEqual(h['source'], 'reading_rules')
            self.assertTrue(h['tag'])
            self.assertTrue(h['note'])

    def test_rules_do_not_fire_on_unrelated_text(self):
        hits = reader.match_reading_rules(self.db, '三角形内角和是一百八十度。', ['内角和'])
        self.assertEqual(hits, [])

    def test_keyword_hits_present_in_analyze_result(self):
        source = '注意：定义是关键，因此需要复述。'
        payload = {'mode': 'reading', 'mime': 'text/plain', 'name': '规则样例.txt',
                   'content': base64.b64encode(source.encode()).decode()}

        def model(*args, **kwargs):
            return {'text': json.dumps({
                'title': '规则样例', 'text': source, 'summary': '检验关键词识别',
                'concepts': ['定义'],
                'annotations': [{'kind': '重点', 'quote': '定义', 'note': '核心'}],
            })}

        with patch.object(reader.llm_gateway, 'load_config',
                          return_value={'LLM_MODE': 'live', 'LLM_API_KEY': 'fixture'}):
            result = reader.dispatch(self.db, self.lock, model, self.owner,
                                     'POST', 'analyze', {}, payload)
        self.assertIn('keyword_hits', result)
        self.assertTrue(any(h['keyword'] == '注意' for h in result['keyword_hits']))
        self.assertTrue(any(h['keyword'] == '定义' for h in result['keyword_hits']))
        # 原字段不丢
        self.assertEqual(result['title'], '规则样例')
        self.assertEqual(len(result['annotations']), 1)

    def test_web_search_sources_traceable_when_enabled(self):
        """联网检索：concepts 作为查询词，来源可追溯（用受控 search_web 验证接线）。"""
        source = '定义：被动运输需要能量吗？'
        payload = {'mode': 'reading', 'mime': 'text/plain', 'name': '联网.txt', 'web': True,
                   'content': base64.b64encode(source.encode()).decode()}
        seen = {}

        def model(*args, **kwargs):
            return {'text': json.dumps({
                'title': '联网样例', 'text': source, 'summary': '联网来源',
                'concepts': ['被动运输'], 'annotations': [],
            })}

        def fake_search(query, enabled):
            seen['query'], seen['enabled'] = query, enabled
            return {'status': 'ok', 'sources': [
                {'title': '受控来源', 'url': 'https://example.org/note', 'source': 'fixture', 'content': '样例'}]}

        with patch.object(reader.llm_gateway, 'load_config',
                          return_value={'LLM_MODE': 'live', 'LLM_API_KEY': 'fixture'}), \
             patch.object(reader.assistant, 'search_web', side_effect=fake_search):
            result = reader.dispatch(self.db, self.lock, model, self.owner,
                                     'POST', 'analyze', {}, payload)
        self.assertEqual(seen['query'], '被动运输')
        self.assertTrue(seen['enabled'])
        self.assertEqual(result['web_status'], 'ok')
        self.assertEqual(result['sources'][0]['url'], 'https://example.org/note')


if __name__ == '__main__':
    unittest.main()
