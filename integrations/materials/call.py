"""Call the three-node Langflow with local project attachments (standard library only)."""
import argparse
import base64
import getpass
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flow-url", default=os.environ.get("MATERIALS_FLOW_URL"),
                        help="完整的 Langflow /api/v1/run/<flow_id> 地址")
    sub = parser.add_subparsers(dest="operation", required=True)
    submit = sub.add_parser("submit", aliases=["organize"])
    for field in ("project-name", "business-tag", "source-language", "target-language"):
        submit.add_argument("--" + field, required=True)
    text = submit.add_mutually_exclusive_group()
    text.add_argument("--requirements", default="")
    text.add_argument("--requirements-file", type=Path, help="从 UTF-8 文件读取完整文字要求")
    submit.add_argument("--document", type=Path, action="append", default=[])
    submit.add_argument("--image", type=Path, action="append", default=[], help="允许读取 Markdown 目录外的指定配图")
    submit.add_argument("--submission-key", type=uuid.UUID)
    submit.add_argument("--output-mode", choices=("prompt_only", "documents"), help=argparse.SUPPRESS)
    sub.add_parser("status").add_argument("task_id")
    result = sub.add_parser("result")
    result.add_argument("task_id")
    result.add_argument("--output", type=Path, required=True)
    result.add_argument("--business-tag", help="原提交的业务标签，用于校验本次下载")
    result.add_argument("--save-markdown", action="store_true", help="在输出 JSON 的同目录按返回文件名保存 Prompt 和附件 Markdown")
    args = parser.parse_args()
    if not args.flow_url:
        parser.error("请设置 MATERIALS_FLOW_URL 或传 --flow-url。")
    key = os.environ.get("LANGFLOW_API_KEY") or getpass.getpass("Langflow API Key（隐藏）：")
    payload = {"operation": args.operation}
    if args.operation in ("submit", "organize"):
        submission = str(args.submission_key or uuid.uuid4())
        print("submission_key=" + submission, file=sys.stderr, flush=True)
        if args.image or any(p.suffix.lower() in (".md", ".markdown") for p in args.document):
            if __package__:
                from .material_client import make_documents
            else:
                from material_client import make_documents
            documents = make_documents(args.document, args.image)
        else:
            documents = [{"source_filename": p.name, "content_base64": base64.b64encode(p.read_bytes()).decode("ascii")}
                         for p in args.document]
        payload.update(project_name=args.project_name, business_tag=args.business_tag,
                       source_language=args.source_language, target_language=args.target_language,
                       translation_requirements=(args.requirements_file.read_text(encoding="utf-8-sig")
                                                 if args.requirements_file else args.requirements), submission_key=submission,
                       documents=documents)
        if args.output_mode:
            payload["output_mode"] = args.output_mode
    else:
        payload["task_id"] = args.task_id
    body = {"input_type": "chat", "output_type": "chat", "output_component": "ChatOutput-Materials",
            "input_value": json.dumps(payload, ensure_ascii=False)}
    req = Request(args.flow_url, data=json.dumps(body, ensure_ascii=False).encode(),
                  headers={"Content-Type": "application/json", "x-api-key": key})
    try:
        with build_opener(NoRedirect()).open(req, timeout=120) as response:
            run = json.load(response)
    except HTTPError as exc:
        raise SystemExit(f"Langflow HTTP {exc.code}") from None
    values = [json.loads(node["results"]["message"]["text"]) for group in run["outputs"]
              for node in group["outputs"] if node["component_id"] == "ChatOutput-Materials"]
    if len(values) != 1 or not isinstance(values[0], dict):
        raise SystemExit("Langflow 未返回材料节点结果。")
    value = values[0]
    if args.operation == "result" and "error" not in value:
        if args.save_markdown or args.business_tag:
            if __package__:
                from .material_client import check_result, save_result
            else:
                from material_client import check_result, save_result
        if args.save_markdown:
            save_result(args.output.parent, value, json_name=args.output.name, business_tag=args.business_tag)
        else:
            if args.business_tag:
                check_result(value, business_tag=args.business_tag)
            elif (not isinstance(value.get("documents_markdown"), list) or
                  (value.get("processing_mode") != "organize" and not isinstance(value.get("translation_prompt"), str))):
                raise SystemExit("结果缺少 Prompt 或 Markdown 列表。")
            args.output.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        print(args.output)
    else:
        print(json.dumps(value, ensure_ascii=False, indent=2))
    return 1 if "error" in value else 0


if __name__ == "__main__":
    sys.exit(main())
