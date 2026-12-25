#!/usr/bin/env python3
"""マネーフォワード クラウド会計へ、月末日付の定額売上仕訳を登録する。

使い方:
    python mf_monthly_sales.py 2026-04 2026-12 --dry-run
    python mf_monthly_sales.py 2026-04 2026-12

- 開始・終了年月（YYYY-MM）の各月について、月末日付で
  借方「売掛金」/ 貸方「売上高」の仕訳を登録する。
- 登録前にその月の既存仕訳を確認し、登録済みなら表示してスキップする。
  判定が曖昧な既存仕訳がある月は、二重登録を避けるため登録せず「要確認」と表示する
  （--force で登録できる）。
- 認証は APIキー方式。APIキーは環境変数 MF_API_KEY か、OSの資格情報ストア
  （Windows資格情報マネージャー / macOSキーチェーン / LinuxのSecret Service。
  要 `pip install keyring`）から読む。コードや設定ファイルには書かない。
- 金額・科目・税区分などは config.json で指定する（config.example.json 参照）。
  金額は「税込金額」で指定する。API へ送る value は税込として解釈され、
  税抜経理の場合はマネーフォワード側で税抜金額へ展開される。

Python 3.11 以上の標準ライブラリだけで動く。OSの資格情報ストアから
APIキーを読む場合のみ、任意で `keyring` ライブラリを使う。
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

AUTH_URL = "https://api.biz.moneyforward.com/auth/exchange"
API_BASE = "https://api-accounting.moneyforward.com/api/v3"
# 会計APIのレート制限はアクセストークンごとに毎秒3回まで。
REQUEST_INTERVAL_SEC = 0.4
MAX_MONTHS = 120

DEFAULT_CONFIG = {
    "office_code": "",
    "monthly_amount_tax_included": 0,
    "amount_overrides_tax_included": {},
    "debit_account_name": "売掛金",
    "credit_account_name": "売上高",
    "debit_sub_account_name": None,
    "credit_sub_account_name": None,
    "tax_name": "課税売上 10%",
    "trade_partner_code": None,
    "remark_template": "{year}年{month}月分 売上",
}


class AppError(Exception):
    """利用者にそのまま見せるエラー。"""


class UncertainWriteError(AppError):
    """POST の結果が分からない（タイムアウト等）。再送せず確認が必要。"""


# ---------------------------------------------------------------------------
# 年月まわり
# ---------------------------------------------------------------------------

YM_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def parse_ym(text: str) -> tuple[int, int]:
    m = YM_RE.match(text.strip())
    if not m:
        raise AppError(f"年月は YYYY-MM 形式で指定してください: {text!r}")
    return int(m.group(1)), int(m.group(2))


def iter_months(start: tuple[int, int], end: tuple[int, int]) -> list[tuple[int, int]]:
    if start > end:
        raise AppError("開始年月が終了年月より後になっています。")
    months = []
    year, month = start
    while (year, month) <= end:
        months.append((year, month))
        month += 1
        if month > 12:
            year, month = year + 1, 1
    if len(months) > MAX_MONTHS:
        raise AppError(f"対象が {len(months)} か月あります。一度に処理できるのは {MAX_MONTHS} か月までです。")
    return months


def month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def ym_text(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def journal_key(year: int, month: int) -> str:
    """このスクリプトが登録した仕訳を後から特定するためのキー（メモに入れる）。"""
    return f"mf-monthly-sales:{ym_text(year, month)}"


def journal_tag(year: int, month: int) -> str:
    # タグは1つ20字まで。
    return f"sales-{ym_text(year, month)}"


# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------


@dataclass
class Config:
    office_code: str = ""
    monthly_amount_tax_included: int = 0
    amount_overrides_tax_included: dict = field(default_factory=dict)
    debit_account_name: str = "売掛金"
    credit_account_name: str = "売上高"
    debit_sub_account_name: str | None = None
    credit_sub_account_name: str | None = None
    tax_name: str | None = "課税売上 10%"
    trade_partner_code: str | None = None
    remark_template: str = "{year}年{month}月分 売上"

    def amount_for(self, year: int, month: int) -> int:
        override = self.amount_overrides_tax_included.get(ym_text(year, month))
        amount = override if override is not None else self.monthly_amount_tax_included
        if not isinstance(amount, int) or amount <= 0:
            raise AppError(
                f"{ym_text(year, month)} の金額が設定されていません。"
                "config.json の monthly_amount_tax_included（税込）か --amount を指定してください。"
            )
        return amount

    def remark_for(self, year: int, month: int) -> str:
        return self.remark_template.format(year=year, month=month)


def load_config(path: str | None) -> Config:
    data = dict(DEFAULT_CONFIG)
    config_path = Path(path) if path else Path("config.json")
    if config_path.exists():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise AppError(f"{config_path} の JSON が壊れています: {e}") from e
        unknown = set(loaded) - set(DEFAULT_CONFIG)
        if unknown:
            raise AppError(f"{config_path} に未知の項目があります: {', '.join(sorted(unknown))}")
        data.update(loaded)
    elif path:
        raise AppError(f"設定ファイルが見つかりません: {config_path}")
    return Config(**data)


# ---------------------------------------------------------------------------
# APIキーの取得（環境変数 -> OSの資格情報ストア）
# ---------------------------------------------------------------------------

KEYRING_SERVICE = "mf-monthly-sales"
KEYRING_USERNAME = "MF_API_KEY"


def _load_keyring():
    try:
        import keyring
    except ImportError:
        return None
    return keyring


def get_api_key(environ=None, keyring_module=None) -> str:
    """APIキーを取得する。環境変数 MF_API_KEY を優先し、なければ
    OSの資格情報ストア（keyring ライブラリ経由）から読む。

    保管庫が使えない環境で keyring が平文ファイル保存の代替バックエンドに
    落ちている場合は、平文保存を避けるため使わずにエラーにする。
    """
    environ = os.environ if environ is None else environ
    from_env = (environ.get("MF_API_KEY") or "").strip()
    if from_env:
        return from_env

    keyring = _load_keyring() if keyring_module is None else keyring_module
    if keyring is None:
        return ""
    try:
        backend = keyring.get_keyring()
        backend_name = f"{type(backend).__module__}.{type(backend).__name__}".lower()
        if "plaintext" in backend_name or backend_name.startswith("keyrings.alt"):
            raise AppError(
                "OSの資格情報ストアが使えず、keyring が平文ファイル保存の"
                "代替バックエンドになっています。平文保存を避けるため中断しました。"
                "`python -m keyring diagnose` でバックエンドを確認するか、"
                "環境変数 MF_API_KEY を使ってください。"
            )
        if "fail" in backend_name:
            return ""
        return (keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME) or "").strip()
    except AppError:
        raise
    except Exception as e:  # 保管庫がロックされている等
        raise AppError(
            f"OSの資格情報ストアからAPIキーを読めませんでした: {e}。"
            "保管庫のロック解除や `python -m keyring diagnose` を確認するか、"
            "環境変数 MF_API_KEY を使ってください。"
        ) from e


# ---------------------------------------------------------------------------
# マネーフォワード クラウド会計API クライアント
# ---------------------------------------------------------------------------


class MoneyForwardClient:
    def __init__(self, api_key: str, office_code: str, sleep=time.sleep):
        self.api_key = api_key
        self.office_code = office_code
        self._sleep = sleep
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._last_request_at = 0.0

    # -- HTTP 基盤 ----------------------------------------------------------
    def _throttle(self) -> None:
        wait = REQUEST_INTERVAL_SEC - (time.monotonic() - self._last_request_at)
        if wait > 0:
            self._sleep(wait)
        self._last_request_at = time.monotonic()

    def _request(self, method: str, url: str, *, headers=None, body=None, timeout=30):
        req = urllib.request.Request(url, method=method, data=body)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        self._throttle()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                payload = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                payload = {"raw": raw.decode("utf-8", "replace")[:500]}
            return e.code, payload
        except (urllib.error.URLError, TimeoutError) as e:
            if method == "POST":
                raise UncertainWriteError(
                    "登録リクエストの結果を確認できませんでした（通信エラー）。"
                    "二重登録を避けるため自動では再送しません。"
                    "マネーフォワードの仕訳帳を確認してから、同じコマンドを再実行してください"
                    "（登録済みならスキップされます）。"
                ) from e
            raise AppError(f"通信エラー: {e}") from e

    def _get_token(self) -> str:
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        status, payload = self._request(
            "POST", AUTH_URL, headers={"Authorization": f"Bearer {self.api_key}"}, body=b""
        )
        if status != 200 or "access_token" not in payload:
            raise AppError(
                f"APIキーの認証に失敗しました（HTTP {status}）。"
                "保存したAPIキーと、アプリポータルでのAPIキー設定を確認してください。"
                f" 応答: {json.dumps(payload, ensure_ascii=False)[:300]}"
            )
        self._token = payload["access_token"]
        self._token_expires_at = time.time() + int(payload.get("expires_in", 3600))
        return self._token

    def call(self, method: str, path: str, *, params=None, json_body=None):
        """会計APIを呼ぶ。429 のときだけ待って再試行する（POST の二重登録防止のため、
        タイムアウトや 5xx では再送しない）。"""
        query = dict(params or {})
        if path != "/accessible_offices":
            if not self.office_code:
                raise AppError("config.json に office_code（事業者番号）を設定してください。--list-offices で確認できます。")
            query["office_code"] = self.office_code
        url = API_BASE + path
        if query:
            # API が返す ID は最初から URL エンコード済み。params にそのまま渡すと
            # 二重エンコードになるため、一度デコードしてから組み立てる。
            query = {k: urllib.parse.unquote(str(v)) for k, v in query.items()}
            url += "?" + urllib.parse.urlencode(query)
        body = json.dumps(json_body).encode("utf-8") if json_body is not None else None

        for attempt in range(5):
            headers = {"Authorization": f"Bearer {self._get_token()}"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            status, payload = self._request(method, url, headers=headers, body=body)
            if status == 429:
                self._sleep(1.0 * (attempt + 1))
                continue
            if 200 <= status < 300:
                return payload
            raise AppError(
                f"APIエラー（{method} {path}, HTTP {status}）: "
                f"{json.dumps(payload, ensure_ascii=False)[:500]}"
            )
        raise AppError(f"レート制限（429）が続いたため中断しました: {method} {path}")

    # -- 個別エンドポイント --------------------------------------------------
    def list_offices(self) -> list[dict]:
        return self.call("GET", "/accessible_offices").get("accessible_offices", [])

    def list_accounts(self) -> list[dict]:
        return self.call("GET", "/accounts", params={"available": "true"}).get("accounts", [])

    def list_taxes(self) -> list[dict]:
        return self.call("GET", "/taxes").get("taxes", [])

    def list_journals(self, start: date, end: date) -> list[dict]:
        """期間内の仕訳を全ページ取得する。

        仕訳一覧は「指定日を含む会計期間」の仕訳しか返らないため、
        呼び出し側で月ごとに分けて呼ぶこと（期をまたいでも漏れない）。
        """
        journals: list[dict] = []
        page = 1
        while True:
            res = self.call(
                "GET",
                "/journals",
                params={
                    "start_date": start.isoformat(),
                    "end_date": end.isoformat(),
                    "per_page": 1000,
                    "page": page,
                },
            )
            journals.extend(res.get("journals", []))
            total_pages = (res.get("metadata") or {}).get("total_pages", 1)
            if page >= total_pages:
                return journals
            page += 1

    def create_journal(self, payload: dict) -> dict:
        return self.call("POST", "/journals", json_body=payload)


# ---------------------------------------------------------------------------
# マスタ解決（名前 -> ID）
# ---------------------------------------------------------------------------


def normalize_name(name: str) -> str:
    return re.sub(r"[\s　]+", "", name or "")


def find_by_name(items: list[dict], name: str, kind: str) -> dict:
    matches = [i for i in items if normalize_name(i.get("name", "")) == normalize_name(name)]
    if not matches:
        candidates = "、".join(sorted({i.get("name", "") for i in items if name[:2] in i.get("name", "")})[:10])
        hint = f" 近い候補: {candidates}" if candidates else ""
        raise AppError(f"{kind}「{name}」が見つかりません。--list-accounts / --list-taxes で正式名称を確認してください。{hint}")
    if len(matches) > 1:
        raise AppError(f"{kind}「{name}」が複数見つかりました。マネーフォワード側のマスタを確認してください。")
    return matches[0]


def sub_accounts_of(account: dict) -> list[dict]:
    for key in ("sub_accounts", "subAccounts", "children"):
        if isinstance(account.get(key), list):
            return account[key]
    return []


@dataclass
class Masters:
    debit_account: dict
    credit_account: dict
    debit_sub_account: dict | None
    credit_sub_account: dict | None
    tax: dict | None


def resolve_masters(client, config: Config) -> Masters:
    accounts = client.list_accounts()
    debit = find_by_name(accounts, config.debit_account_name, "勘定科目")
    credit = find_by_name(accounts, config.credit_account_name, "勘定科目")
    debit_sub = (
        find_by_name(sub_accounts_of(debit), config.debit_sub_account_name, "補助科目")
        if config.debit_sub_account_name
        else None
    )
    credit_sub = (
        find_by_name(sub_accounts_of(credit), config.credit_sub_account_name, "補助科目")
        if config.credit_sub_account_name
        else None
    )
    tax = None
    if config.tax_name:
        # 税区分を省略すると科目の既定税区分が使われ、古い税率のまま残っている
        # ことがあるため、明示指定を基本にする。
        tax = find_by_name(client.list_taxes(), config.tax_name, "税区分")
    return Masters(debit, credit, debit_sub, credit_sub, tax)


# ---------------------------------------------------------------------------
# 登録済み判定
# ---------------------------------------------------------------------------


@dataclass
class MonthPlan:
    year: int
    month: int
    amount: int
    status: str  # "registered" | "missing" | "review"
    detail: str = ""
    existing: list[dict] = field(default_factory=list)


def _branch_sides(journal: dict):
    for branch in journal.get("branches") or []:
        yield branch, branch.get("debitor") or {}, branch.get("creditor") or {}


def _amount_candidates(amount_tax_included: int) -> set[int]:
    # 読み戻した仕訳の金額は税抜展開されている場合があるため、税込と税抜の両方を見る。
    return {amount_tax_included, round(amount_tax_included * 10 / 11), round(amount_tax_included * 100 / 108)}


def classify_month(
    year: int,
    month: int,
    amount: int,
    journals: list[dict],
    masters: Masters,
    config: Config,
) -> MonthPlan:
    key = journal_key(year, month)
    tag = journal_tag(year, month)
    remark = config.remark_for(year, month)
    month_labels = {remark, f"{year}年{month}月", f"{year}/{month}", ym_text(year, month)}
    credit_id = masters.credit_account.get("id")
    debit_id = masters.debit_account.get("id")
    candidates = _amount_candidates(amount)

    strong, heuristic, partial = [], [], []
    for journal in journals:
        memo = journal.get("memo") or ""
        tags = journal.get("tags") or []
        if key in memo or tag in tags:
            strong.append(journal)
            continue
        for branch, debitor, creditor in _branch_sides(journal):
            if creditor.get("account_id") != credit_id:
                continue
            text = f"{memo} {branch.get('remark') or ''}"
            label_hit = any(label in text for label in month_labels)
            amount_hit = creditor.get("value") in candidates
            debit_hit = debitor.get("account_id") == debit_id
            if label_hit or (amount_hit and debit_hit):
                heuristic.append(journal)
            else:
                partial.append(journal)
            break

    if strong:
        return MonthPlan(year, month, amount, "registered", "このスクリプトで登録済み", strong)
    if heuristic:
        return MonthPlan(year, month, amount, "registered", "同月・同科目・同金額または同摘要の仕訳あり（手入力等）", heuristic)
    if partial:
        return MonthPlan(
            year, month, amount, "review",
            "同じ月に売上科目の仕訳があるが、金額・摘要が一致しない。二重登録を避けて登録しない（--force で登録）",
            partial,
        )
    return MonthPlan(year, month, amount, "missing")


def build_payload(plan: MonthPlan, masters: Masters, config: Config) -> dict:
    debitor = {"account_id": masters.debit_account["id"], "value": plan.amount}
    if masters.debit_sub_account:
        debitor["sub_account_id"] = masters.debit_sub_account["id"]
    if config.trade_partner_code:
        debitor["trade_partner_code"] = config.trade_partner_code
    creditor = {"account_id": masters.credit_account["id"], "value": plan.amount}
    if masters.credit_sub_account:
        creditor["sub_account_id"] = masters.credit_sub_account["id"]
    if masters.tax:
        creditor["tax_id"] = masters.tax["id"]
    remark = config.remark_for(plan.year, plan.month)
    return {
        "journal": {
            "transaction_date": month_end(plan.year, plan.month).isoformat(),
            "journal_type": "journal_entry",
            "memo": f"{remark} [{journal_key(plan.year, plan.month)}]",
            "tags": [journal_tag(plan.year, plan.month)],
            "branches": [{"debitor": debitor, "creditor": creditor, "remark": remark}],
        }
    }


# ---------------------------------------------------------------------------
# 実行
# ---------------------------------------------------------------------------


def plan_months(client, config: Config, masters: Masters, months) -> list[MonthPlan]:
    plans = []
    for year, month in months:
        amount = config.amount_for(year, month)
        journals = client.list_journals(date(year, month, 1), month_end(year, month))
        plans.append(classify_month(year, month, amount, journals, masters, config))
    return plans


def describe_existing(journal: dict) -> str:
    parts = [journal.get("transaction_date") or "?"]
    memo = journal.get("memo")
    if memo:
        parts.append(memo)
    if journal.get("id"):
        parts.append(f"id={journal['id']}")
    return " / ".join(parts)


def run(args) -> int:
    config = load_config(args.config)
    if args.amount is not None:
        config.monthly_amount_tax_included = args.amount
    if args.office_code:
        config.office_code = args.office_code

    api_key = get_api_key()
    if not api_key:
        raise AppError(
            "APIキーが見つかりません。環境変数 MF_API_KEY に入れるか、"
            "`pip install keyring` のうえ "
            "`python -m keyring set mf-monthly-sales MF_API_KEY` で"
            "OSの資格情報ストアに保存してください（README参照）。"
        )
    client = MoneyForwardClient(api_key, config.office_code)

    if args.list_offices:
        for office in client.list_offices():
            print(f"{office.get('code')}\t{office.get('name')}\t{office.get('type', '')}")
        return 0
    if args.list_accounts:
        for account in client.list_accounts():
            print(account.get("name"))
            for sub in sub_accounts_of(account):
                print(f"  └ {sub.get('name')}")
        return 0
    if args.list_taxes:
        for tax in client.list_taxes():
            print(tax.get("name"))
        return 0

    if not args.start or not args.end:
        raise AppError("開始年月と終了年月を指定してください（例: 2026-04 2026-12）。")
    months = iter_months(parse_ym(args.start), parse_ym(args.end))
    masters = resolve_masters(client, config)
    plans = plan_months(client, config, masters, months)

    to_register = []
    needs_review = False
    for plan in plans:
        label = ym_text(plan.year, plan.month)
        end = month_end(plan.year, plan.month).isoformat()
        if plan.status == "registered":
            print(f"{label}: 登録済み（{plan.detail}）")
            for journal in plan.existing:
                print(f"    既存: {describe_existing(journal)}")
        elif plan.status == "review" and not args.force:
            needs_review = True
            print(f"{label}: 要確認のため登録しません（{plan.detail}）")
            for journal in plan.existing:
                print(f"    既存: {describe_existing(journal)}")
        else:
            note = "（--force）" if plan.status == "review" else ""
            print(f"{label}: 未登録 -> {end} に {plan.amount:,}円（税込）で登録{note}")
            to_register.append(plan)

    if not to_register:
        print("登録する月はありません。")
        return 2 if needs_review else 0
    if args.dry_run:
        print(f"--dry-run のため登録しません（対象 {len(to_register)} か月）。")
        return 2 if needs_review else 0
    if not args.yes:
        if not sys.stdin.isatty():
            raise AppError("対話入力ができない環境です。内容を確認のうえ --yes を付けて実行してください。")
        answer = input(f"上記 {len(to_register)} か月分を登録しますか？ [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("中止しました。")
            return 2 if needs_review else 0

    for plan in to_register:
        created = client.create_journal(build_payload(plan, masters, config))
        journal = created.get("journal") or {}
        print(f"{ym_text(plan.year, plan.month)}: 登録しました（id={journal.get('id', '?')}）")
    return 2 if needs_review else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="マネーフォワード クラウド会計へ月末日付の定額売上を登録する")
    parser.add_argument("start", nargs="?", help="開始年月 YYYY-MM")
    parser.add_argument("end", nargs="?", help="終了年月 YYYY-MM")
    parser.add_argument("--config", help="設定ファイル（既定: config.json）")
    parser.add_argument("--amount", type=int, help="月額（税込）。config.json の値を上書きする")
    parser.add_argument("--office-code", help="事業者番号。config.json の値を上書きする")
    parser.add_argument("--dry-run", action="store_true", help="登録せず、登録済み／未登録の判定だけ表示する")
    parser.add_argument("--yes", action="store_true", help="確認プロンプトを省略する")
    parser.add_argument("--force", action="store_true", help="要確認の月も登録する（二重登録に注意）")
    parser.add_argument("--list-offices", action="store_true", help="APIキーで操作できる事業者一覧を表示する")
    parser.add_argument("--list-accounts", action="store_true", help="勘定科目・補助科目の一覧を表示する")
    parser.add_argument("--list-taxes", action="store_true", help="税区分の一覧を表示する")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except AppError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
