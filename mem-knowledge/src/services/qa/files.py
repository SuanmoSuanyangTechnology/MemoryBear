"""问答导出保持 CSV 表头及半角井号规则。文件读取和格式校验在浏览器完成。"""

import csv
import io
import json
from datetime import timedelta

COLUMNS = ("问题", "答案", "相似问", "反例", "状态", "来源", "更新时间")
PHRASE_SEPARATOR = "#"


def _multiple(values):
    if any(PHRASE_SEPARATOR in v or v.startswith("[") for v in values):
        return json.dumps(values, ensure_ascii=False)
    return PHRASE_SEPARATOR.join(values)


def _cell(value):
    return "'" + value if value.startswith(("=", "+", "-", "@", "'", "\t", "\r", "\n")) else value


def csv_block(rows, *, header=False):
    out = io.StringIO(newline="")
    writer = csv.writer(out, quoting=csv.QUOTE_ALL)
    if header:
        out.write("\ufeff")
        writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow(
            map(
                _cell,
                (
                    row["standard_question"],
                    row["standard_answer"],
                    _multiple(row["similar_questions"]),
                    _multiple(row["negative_questions"]),
                    "已启用" if row["is_enabled"] else "已禁用",
                    row["source"],
                    (row["updated_at"] + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
        )
    return out.getvalue().encode("utf-8")
