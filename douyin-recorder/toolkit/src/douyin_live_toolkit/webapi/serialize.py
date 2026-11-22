from __future__ import annotations

import json

import pandas as pd


def df_records(df: pd.DataFrame) -> list[dict]:
    """把 DataFrame 转成 JSON 安全的 list[dict]。

    直接用 pandas 自带的 to_json 做转换 (而不是 to_dict)，因为 to_dict 在列里混有
    None/NaN 时会把该列变成 object dtype，里面的数字仍然是 numpy.int64/float64，
    starlette 用标准库 json.dumps 序列化时会直接报 500；pandas 的 to_json 能正确
    把 numpy 数值类型转成原生 JSON 数字，且自带 NaN/NaT -> null 处理。
    """
    if df is None or df.empty:
        return []
    return json.loads(df.to_json(orient="records", date_format="iso"))
