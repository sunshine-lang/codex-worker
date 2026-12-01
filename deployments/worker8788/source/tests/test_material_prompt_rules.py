import json

import pytest
from fastapi.testclient import TestClient

from codex_remote_worker.material_agent import CORE_HEADING, TB_TM_RULES, finalize_translation_prompt
from codex_remote_worker.material_service import create_material_app
from test_materials import AUTH, ROUTE, example_prompt, request, settings, wait


@pytest.mark.parametrize("tag", ["ict", "IM", "专利", "finance"])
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
    assert "所有已生效且匹配率为 100% 的术语都必须采用指定译法" in prompt
    assert "匹配率为 100% 的生效候选译文应重点参考" in prompt
    assert "与强制 TB 冲突时，采用 TB 指定的译法" in prompt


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
