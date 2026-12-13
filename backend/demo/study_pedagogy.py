"""Original instructional design; no external classroom runtime dependency."""
def build_pedagogy_prompt(mode):
    if mode not in ('reading', 'question'):
        raise ValueError('unknown study mode')
    focus = ('区分题目背景、时间、条件与所求；标记易错条件，分步解答并回代检验。' if mode == 'question' else '提取作者主张、证据和适用范围；区分原文与解释，用提示问题辅助主动回忆。')
    return focus + '设计一道同知识点变式和一道迁移题，不仅替换数字。分别给出可独立作答的题设、正确答案与校验依据；最后提出一个反思思考问题。'
