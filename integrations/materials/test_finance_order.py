from copy import deepcopy
from pathlib import Path
import runpy

import pytest
from openpyxl import Workbook, load_workbook


def test_order_refill_binds_version_and_distinguishes_identical_visible_text(tmp_path, monkeypatch):
    here = Path(__file__).resolve().parent
    monkeypatch.syspath_prepend(str(here.parents[1]/"deployments/worker8788/source/src"))
    api = runpy.run_path(str(here/"finance_order.py"))
    path = tmp_path/"terms.xlsx"
    book = Workbook()
    source = book.active
    for v,t in [("en", "zh"), ("Go", None), ("<p>Go</p>", None), (1, None),
                ("Already done", "已完成"), ('<a href="https://example.test/?a=b">Go</a>', None)]:
        source.append([v,t])
    book.save(path)
    original = api["extract_workbook"](path, path.name, 1, "en", "zh")
    order, mapping = api["build_order"]([original], "finance", "en", "zh")
    result = deepcopy(order)
    outputs = ["前往", "去看看", "点击 & 查看"]
    for segment, target in zip(result["segments"], outputs, strict=True):
        segment["target_text"] = target
    refill = api["refill_workbooks"]
    assert refill(tmp_path, tmp_path/"ok", mapping, order, result) == 3
    book = load_workbook(tmp_path/"ok"/path.name)
    assert [cell.value for cell in book.active["B"]] == ["zh", "前往", "<p>去看看</p>", 1, "已完成",
                                                        '<a href="https://example.test/?a=b">点击 &amp; 查看</a>']
    book.close()
    broken = deepcopy(mapping)
    broken["files"][0]["sheets"][0]["rows"][1]["html"] = False
    with pytest.raises(ValueError, match="文字区间"):
        refill(tmp_path, tmp_path/"wrong", broken, order, result)
    wrong = deepcopy(result)
    wrong["segments"].reverse()
    with pytest.raises(ValueError, match="句段身份"):
        refill(tmp_path, tmp_path/"wrong", mapping, order, wrong)
    wrong = deepcopy(result)
    wrong["segments"][0]["target_text"] = "译" * 32768
    with pytest.raises(ValueError, match="长度限制"):
        refill(tmp_path, tmp_path/"wrong", mapping, order, wrong)
    with path.open("ab") as f:
        f.write(b"updated revision")
    with pytest.raises(ValueError, match="版本发生变化"):
        refill(tmp_path, tmp_path/"wrong", mapping, order, result)
    assert not (tmp_path/"wrong").exists()
