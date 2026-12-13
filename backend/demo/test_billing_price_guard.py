# -*- coding: utf-8 -*-
"""护栏 #2（架构 27）：模型↔积分 价目护栏。

运行： python test_billing_price_guard.py

锁死「换模型名后流水记了新名、却按 deepseek-chat 默认价静默错价」这一根因：
  * register_model_price 显式登记后 price_of 命中新价目；
  * assert_models_priced 对任何未登记模型 fail-fast（server.main 启动即调用）；
  * is_model_priced 判断；
  * price_of(strict=True) 对未登记模型抛异常；
  * price_of(strict=False) 对未登记模型回落默认价目但发 warnings（绝不静默）。
"""
import os
import sys
import unittest
import warnings

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import billing  # noqa: E402


class PriceGuardTest(unittest.TestCase):
    def setUp(self):
        # 每个用例用干净模块状态：仅保留默认价目，杜绝用例间污染
        billing._MODEL_PRICES.clear()
        billing._MODEL_PRICES["deepseek-chat"] = dict(billing._DEFAULT_PRICE)

    def test_default_price_of(self):
        p = billing.price_of("deepseek-chat")
        self.assertEqual(p["p_in"], 4)    # v4.72 会员积分制价目
        self.assertEqual(p["p_out"], 16)

    def test_register_model_price_takes_effect(self):
        billing.register_model_price("deepseek-reasoner", p_in=100, p_out=400)
        self.assertTrue(billing.is_model_priced("deepseek-reasoner"))
        p = billing.price_of("deepseek-reasoner")
        self.assertEqual(p["p_in"], 100)
        self.assertEqual(p["p_out"], 400)

    def test_assert_models_priced_passes_for_known(self):
        billing.assert_models_priced(["deepseek-chat"])  # 不抛

    def test_assert_models_priced_fails_for_unknown(self):
        with self.assertRaises(ValueError):
            billing.assert_models_priced(["deepseek-reasoner"])

    def test_price_of_strict_raises_on_unknown(self):
        with self.assertRaises(ValueError):
            billing.price_of("nope", strict=True)

    def test_price_of_nonstrict_warns_on_unknown(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            p = billing.price_of("nope", strict=False)
            self.assertEqual(p["p_in"], 4)  # 回落默认价目（v4.72 数值）
        self.assertTrue(
            any("UNVERIFIED_MODEL_PRICE" in str(w.message) for w in caught),
            "未知模型计费必须发 UNVERIFIED_MODEL_PRICE 警告，不能静默错价")

    def test_register_rejects_bad_args(self):
        with self.assertRaises(ValueError):
            billing.register_model_price("", p_in=1, p_out=2)
        with self.assertRaises(ValueError):
            billing.register_model_price("x", p_in="a", p_out=2)


if __name__ == "__main__":
    unittest.main()
