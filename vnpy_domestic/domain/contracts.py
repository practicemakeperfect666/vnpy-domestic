"""合约代码规范化 —— 全项目唯一实现。

同一个合约在系统里有三种写法，转换必须只在这里做：

- **CTP**：`rb2610.SHFE` / `MA701.CZCE`（CZCE 年份 1 位、字母大小写按交易所）
- **库内**：`rb2610.SHF` / `MA2701.ZCE`（CZCE 年份 4 位、后缀换回测库的三字母）
- **新浪**：`rb2610` / `MA2610`（无后缀、全小写，akshare 的命名）

历史坑：`RolloverCtaEngine` 里按“当前年份第 2 位”补位，`rollover/table.py` 里按
“十年窗口 + 必要时进一位”补位，两套对跨年合约会给出不同结果。这里保留两个分支的
原始行为（`ctp` 用前者、`db` 用后者），只把入口收敛成一个。
"""

from __future__ import annotations

from datetime import datetime

# 这些交易所的 CTP 合约代码字母小写，其余（CZCE/CFFEX）大写
LOWER_CASE_EXCHANGES = ("DCE", "SHFE", "INE", "GFEX")


def split_symbol(code: str) -> tuple[str, str, str]:
    """'rb2610.SHFE' -> ('rb', '2610', 'SHFE')；没有数字或没有字母时 digits/variety 为空。"""
    body = code.rsplit(".", 1)[0]
    variety = "".join(ch for ch in body if not ch.isdigit())
    digits = body[len(variety):]
    exchange = code.rsplit(".", 1)[1].upper() if "." in code else ""
    return variety, digits, exchange


def variety_of(vt_symbol: str) -> str:
    """'m2701.DCE' -> 'm'（去掉月份数字与交易所后缀）。"""
    return "".join(ch for ch in vt_symbol.rsplit(".", 1)[0] if not ch.isdigit())


def expand_czce_year(symbol: str, year: int | None = None) -> str:
    """CZCE 的 3 位年份补成 4 位：`MA610` -> `MA2610`（新浪/库内用）。

    只处理 CZCE 风格的 3 位数字；其它情况原样返回。
    """
    variety, digits, _suffix = split_symbol(symbol)
    if not variety or not digits.isdigit() or len(digits) != 3:
        return symbol
    return f"{variety}{str(year or datetime.now().year)[2]}{digits}"


def normalize(code: str, exchange: str | None = None, *, target: str = "ctp",
              today: datetime | None = None) -> str:
    """把任意写法收敛到 `target` 指定的格式。

    Parameters
    ----------
    code
        `rb2610`、`RB2610.SHFE`、`MA701`、`SR701.CZCE` 都可以。
    exchange
        `code` 里带后缀时可省略。
    target
        ``ctp``（默认）| ``db``（库内，带三字母后缀）| ``sina``（akshare 用）
    """
    if target == "db":
        # 库内格式有独立的历史包袱（十年窗口 + 交易所后缀映射），
        # 由零依赖的 rollover/table.py 负责；这里只做转发（延迟导入避免环）。
        from vnpy_domestic.rollover.table import normalize_contract_code

        return normalize_contract_code(code, exchange, target="db", today=today.date()
                                       if today else None)

    if "." not in code and exchange is None:
        return code

    variety, digits, suffix = split_symbol(code)
    exchange = (exchange or suffix or "").upper()
    if not variety or not digits.isdigit():
        return f"{code.rsplit('.', 1)[0]}.{exchange}"

    if target == "sina":
        # 新浪：CZCE 补成 4 位年份，其余不变，最后统一小写、去后缀
        body = f"{variety}{digits}"
        if exchange == "CZCE":
            body = expand_czce_year(body, (today or datetime.now()).year)
        return body.lower()

    if target != "ctp":
        raise ValueError(f"未知 target={target!r}，只支持 ctp/db/sina")

    # CTP：CZCE 截成 1 位年份；其余 3 位按当前年份补位
    if exchange == "CZCE":
        if len(digits) == 4:
            digits = digits[1:]
    elif len(digits) == 3:
        digits = str((today or datetime.now()).year)[2] + digits

    variety = variety.lower() if exchange in LOWER_CASE_EXCHANGES else variety.upper()
    return f"{variety}{digits}.{exchange}"


def to_ctp(vt_symbol: str) -> str:
    """最常用的一条：规范化成 CTP InstrumentID。"""
    return normalize(vt_symbol, target="ctp")
