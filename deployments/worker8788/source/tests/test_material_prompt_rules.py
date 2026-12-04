import json

import pytest
from fastapi.testclient import TestClient

from codex_remote_worker.material_agent import CORE_HEADING, TB_TM_RULES, finalize_translation_prompt
from codex_remote_worker.material_service import create_material_app
from test_materials import AUTH, ROUTE, example_prompt, request, settings, wait


EXPECTED_RULES = """除了外部文档，处理当前表格数据时，必须遵循以下引擎层面的强制逻辑：

1. **强制使用生效术语**【核心！】：数据行内提供的 `生效术语` 列（格式如 `中文翻译 (English)`）拥有绝对的替换优先权。只要原文中出现了对应的英文，**必须 100% 使用该列提供的中文译法**，绝对禁止擅自发挥！
2.  **强制参考内嵌翻译记忆库**：翻译系统提示、条件描述时，必须优先查阅 `TM参考示例` 列中标记为“✅【遵从】”的双语对照例句，参照或沿用其原句结构与语气。"""


@pytest.mark.parametrize("tag", ["ict", "life_science", "game", "im", "patent", "finance"])
def test_submit_adds_common_rules_even_when_draft_omits_them(tmp_path, tag):
    draft = example_prompt("根据本单项目要求翻译。")

    async def agent(_settings, _root, session):
        assert EXPECTED_RULES in session.instructions
        return session.prompt(json.dumps({"translation_prompt": draft}))

    with TestClient(create_material_app(settings(tmp_path), agent)) as client:
        receipt = client.post(ROUTE, headers=AUTH, json=request(business_tag=tag))
        assert receipt.status_code == 202
        task_id = receipt.json()["task_id"]
        wait(client, task_id, "completed")
        result = client.get(f"{ROUTE}/{task_id}/result", headers=AUTH).json()

    prompt = result["translation_prompt"]
    assert CORE_HEADING + "\n\n" + EXPECTED_RULES + "\n\n" in prompt
    assert all(prompt.count(rule) == 1 for rule in TB_TM_RULES)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_fenced_heading_and_quoted_rules_survive_repeat_finalization(newline):
    tb_rule, tm_rule = TB_TM_RULES
    example = "客户提供的示例：\n\n```text\n" + CORE_HEADING + "\n" + tb_rule + "\n```"
    project_rule = "本单中 housing 的指定译法为“壳体”。"
    draft_tm = tm_rule.replace("2.  ", "2. ", 1)
    original = example_prompt(example).replace(
        "结合同一标签出现的场景判断译法。", project_rule + "\n" + draft_tm + "\n",
    ).replace("\n", newline)
    first = finalize_translation_prompt(original, [])
    assert finalize_translation_prompt(first, []) == first
    assert example.replace("\n", newline) in first
    assert newline.join([CORE_HEADING, "", *EXPECTED_RULES.splitlines(), "", project_rule]) in first
    assert first.count(tm_rule) == 1
    assert draft_tm not in first


@pytest.mark.parametrize(("previous_tb", "previous_tm"), [
    (
        "- **术语库（TB）**　当前句段中，所有已生效且匹配率为 100% 的术语都必须采用指定译法，交付前逐项核对。"
        "上游明确指定为必用的术语，即使未提供匹配率，也必须遵从。",
        "- **翻译记忆（TM）**　匹配率为 100% 的生效候选译文应重点参考。核对本句含义、上下文、生效术语和客户修订，"
        "吻合时可复用。与强制 TB 冲突时，采用 TB 指定的译法，调整或重新翻译该句。",
    ),
    (
        "- **术语库（TB）**　当前句段的每一条生效术语都必须在译文正文中使用指定译法，无论匹配率高低或是否提供匹配率。"
        "交付前逐条对照，发现漏用或错用时修正译文。",
        "- **翻译记忆（TM）**　当前句段匹配率为 100% 的候选译文应重点参考。核对句意、上下文、生效术语和客户修订，"
        "吻合时可复用。与生效术语冲突时，按术语的指定译法修正或重译。",
    ),
])
def test_previous_published_policy_is_replaced_without_erasing_customer_evidence(previous_tb, previous_tm):
    project_rule = "- **术语库（TB）**　生效术语 housing 的指定译法为“壳体”。"
    quoted = "> 客户提供的旧版说明\n> " + previous_tb
    draft = example_prompt("按项目需求执行。")
    result = finalize_translation_prompt(
        draft.replace(CORE_HEADING, "\n".join([CORE_HEADING, "", previous_tb, previous_tm, "", project_rule, quoted])),
        [],
    )
    assert CORE_HEADING + "\n\n" + EXPECTED_RULES + "\n\n" + project_rule in result
    assert previous_tb not in result.splitlines() and previous_tm not in result
    assert quoted in result
    assert finalize_translation_prompt(result, []) == result
