#!/usr/bin/env python3
"""把 pytest 的 JUnit 报告写成 Actions Summary。

只用标准库：这个步骤在任何项目的依赖装好之前就要能跑，而且测试步骤已经失败时
它仍然要把失败清单留下来，所以它自己永远不决定成败——成败由 pytest 的退出码决定。
"""

from __future__ import annotations

import argparse
import os
import xml.etree.ElementTree as ET

# pytest 给收集失败的用例写死这个 message。这类用例根本没有执行，算进通过率的
# 分母会显示成「0% 通过」，看起来像全部测试都失败了。
COLLECTION_FAILURE = "collection failure"

# 同一个用例可以同时产生断言失败和 teardown 错误：pytest 在 JUnit 里写成两个同名
# testcase，但自己统计时只算一次。按严重度合并，口径才对得上。
SEVERITY = {"passed": 0, "skipped": 1, "errored": 2, "failed": 3}


def read_cases(root: ET.Element) -> dict[str, str]:
    status: dict[str, str] = {}
    for case in root.iter("testcase"):
        classname = (case.get("classname") or "").strip()
        name = (case.get("name") or "").strip()
        node_id = f"{classname}::{name}" if classname else name

        error = case.find("error")
        if error is not None and COLLECTION_FAILURE in (error.get("message") or "").lower():
            current = "errored"
        elif case.find("failure") is not None or error is not None:
            current = "failed"
        elif case.find("skipped") is not None:
            current = "skipped"
        else:
            current = "passed"

        previous = status.get(node_id)
        if previous is None or SEVERITY[current] > SEVERITY[previous]:
            status[node_id] = current
    return status


def of(status: dict[str, str], wanted: str) -> list[str]:
    return [node_id for node_id, state in status.items() if state == wanted]


def render(label: str, junit: str) -> list[str]:
    heading = f"## {label} 测试结果"

    if not os.path.isfile(junit):
        return [
            heading,
            "",
            "测试进程没有产出 JUnit 报告。这是执行失败，不是测试失败，也没有可公布的通过率。",
            "",
            "先看 `Run` 步骤的日志。",
        ]

    try:
        root = ET.parse(junit).getroot()
    except ET.ParseError as exc:
        return [
            heading,
            "",
            f"JUnit 报告无法解析（{exc}）。通常是测试进程被中断，报告只写了一半。",
            "",
            "先看 `Run` 步骤的日志。",
        ]

    status = read_cases(root)
    passed = of(status, "passed")
    failed = of(status, "failed")
    skipped = of(status, "skipped")
    errored = of(status, "errored")

    executed = len(passed) + len(failed)
    rate = f"{len(passed) / executed:.1%}" if executed else "不适用（没有执行的用例）"

    lines = [
        heading,
        "",
        "| 通过 | 失败 | 跳过 | 未执行（收集失败） | 通过率 |",
        "| --- | --- | --- | --- | --- |",
        f"| {len(passed)} | {len(failed)} | {len(skipped)} | {len(errored)} | {rate} |",
        "",
        "通过率按「通过 / (通过 + 失败)」计算，失败包含断言失败与 setup/teardown 错误；"
        "跳过和收集失败的用例没有执行，不计入分母。",
        "",
    ]

    if errored:
        lines += [
            "<details open>",
            f"<summary>未执行：收集失败（{len(errored)}）</summary>",
            "",
            "这些文件在收集阶段就失败了，里面的用例一个都没有运行。这不是测试失败。",
            "",
            "```text",
            *errored,
            "```",
            "",
            "</details>",
            "",
        ]

    if failed:
        lines += [
            "<details open>",
            f"<summary>失败清单（{len(failed)}）</summary>",
            "",
            "```text",
            *failed,
            "```",
            "",
            "</details>",
        ]
    elif not errored:
        # 报告存在但一条用例都没有（pytest 退出码 5，什么都没收集到）：
        # 说「无失败项」会读成绿了，实际上一个都没跑。
        if executed == 0 and not skipped:
            lines.append("报告里没有任何用例。测试没有执行，这不是通过。")
        else:
            lines.append("无失败项。")

    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit", required=True, help="--junitxml 写出的报告路径")
    parser.add_argument("--label", required=True, help="Summary 里显示的套件名")
    args = parser.parse_args()

    block = "\n".join(render(args.label, args.junit)) + "\n"
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(block)
    print(block)


if __name__ == "__main__":
    main()
