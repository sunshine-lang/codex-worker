import json

import pytest
from fastapi.testclient import TestClient

from codex_remote_worker.material_agent import CORE_HEADING, TB_TM_RULES, finalize_translation_prompt
from codex_remote_worker.material_service import create_material_app
from test_materials import AUTH, ROUTE, example_prompt, request, settings, wait


@pytest.mark.parametrize("tag", ["ict", "life_science", "game", "im", "patent", "finance"])
def test_submit_adds_common_rules_even_when_draft_omits_them(tmp_path, tag):
    draft = example_prompt("根据本单项目要求翻译。")

    async def agent(_settings, _root, session):
        assert all(rule in session.instructions for rule in TB_TM_RULES)
        return session.prompt(json.dumps({"translation_prompt": draft}))

    with TestClient(create_material_app(settings(tmp_path), agent)) as client:
        receipt = client.post(ROUTE, headers=AUTH, json=request(business_tag=tag))
        assert receipt.status_code == 202
        task_id = receipt.json()["task_id"]
        wait(client, task_id, "completed")
        result = client.get(f"{ROUTE}/{task_id}/result", headers=AUTH).json()

    prompt = result["translation_prompt"]
    assert CORE_HEADING + "\n\n" + "\n".join(TB_TM_RULES) + "\n\n" in prompt
    assert all(prompt.count(rule) == 1 for rule in TB_TM_RULES)
    assert "每一条生效术语都必须在译文正文中使用指定译法" in prompt
    assert "无论匹配率高低或是否提供匹配率" in prompt
    assert "匹配率为 100% 的候选译文应重点参考" in prompt
    assert "与生效术语冲突时，按术语的指定译法修正或重译" in prompt


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_fenced_heading_and_quoted_rules_survive_repeat_finalization(newline):
    tb_rule, tm_rule = TB_TM_RULES
    example = "客户提供的示例：\n\n```text\n" + CORE_HEADING + "\n" + tb_rule + "\n```"
    project_rule = "本单中 housing 的指定译法为“壳体”。"
    original = example_prompt(example).replace(
        "结合同一标签出现的场景判断译法。", project_rule + "\n" + tm_rule + "\n",
    ).replace("\n", newline)
    first = finalize_translation_prompt(original, [])
    assert finalize_translation_prompt(first, []) == first
    assert example.replace("\n", newline) in first
    assert newline.join([CORE_HEADING, "", tb_rule, tm_rule, "", project_rule]) in first
    assert first.count(tm_rule) == 1


def test_previous_published_policy_is_replaced_without_erasing_customer_evidence():
    previous_tb = (
        "- **术语库（TB）**　当前句段中，所有已生效且匹配率为 100% 的术语都必须采用指定译法，交付前逐项核对。"
        "上游明确指定为必用的术语，即使未提供匹配率，也必须遵从。"
    )
    previous_tm = (
        "- **翻译记忆（TM）**　匹配率为 100% 的生效候选译文应重点参考。核对本句含义、上下文、生效术语和客户修订，"
        "吻合时可复用。与强制 TB 冲突时，采用 TB 指定的译法，调整或重新翻译该句。"
    )
    project_rule = "- **术语库（TB）**　生效术语 housing 的指定译法为“壳体”。"
    quoted = "> 客户提供的旧版说明\n> " + previous_tb
    draft = example_prompt("按项目需求执行。")
    result = finalize_translation_prompt(
        draft.replace(CORE_HEADING, "\n".join([CORE_HEADING, "", previous_tb, previous_tm, "", project_rule, quoted])),
        [],
    )
    assert CORE_HEADING + "\n\n" + "\n".join(TB_TM_RULES) + "\n\n" + project_rule in result
    assert previous_tb not in result.splitlines() and previous_tm not in result
    assert quoted in result
    assert finalize_translation_prompt(result, []) == result
