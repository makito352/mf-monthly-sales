# mf-monthly-sales

マネーフォワード クラウド会計へ、**月末日付の定額売上仕訳**をまとめて登録するスクリプト。

開始・終了年月を指定すると、各月について既存仕訳を確認し、

- 登録済みなら「登録済み」と表示してスキップ
- 未登録なら月末日付で `借方 売掛金 / 貸方 売上高` の仕訳を登録
- 判定が曖昧な既存仕訳がある月は、二重登録を避けて「要確認」として登録しない（`--force` で登録可）

という動きをします。Python 3.11 以上の標準ライブラリだけで動きます
（OSの資格情報ストアからAPIキーを読む場合のみ、任意で `keyring` を使います）。

## 事前準備

### 1. APIキーの発行

公式ガイド: [マネーフォワード クラウド会計APIについて](https://biz.moneyforward.com/support/account/guide/others/ot09.html)

1. [マネーフォワード クラウドのアプリポータル](https://app-portal.moneyforward.com/) の利用を開始する
   （管理コンソールの「全権管理」権限が必要）
2. アプリポータルで APIキーを新規登録する
   - 「利用可能サービス」で **「事業者情報」と「クラウド会計・確定申告」の両方**にチェック
   - キーを有効にする事業者は、自分の会社だけに絞る（漏れたときの影響を小さくするため）
3. 発行されたキーは一度しか表示されないので、次のどちらかで保存する

**方法A（おすすめ）: OSの資格情報ストアに保存する**

Windows資格情報マネージャー、macOSキーチェーン、LinuxのSecret Service
（GNOME Keyring / KWallet）に、`keyring` ライブラリ経由で保存します。
ファイルとして残らないので、誤ってコミットしたり同期フォルダに乗ったりしません。

```bash
pip install keyring
python -m keyring set mf-monthly-sales MF_API_KEY
# プロンプトが出るのでAPIキーを貼る（画面には表示されない）
```

Linuxでは `secret-tool store --label="mf-monthly-sales" service mf-monthly-sales username MF_API_KEY`
でも保存できます。保管庫が使えない環境（WSL2など）では `keyring` が平文ファイル保存の
代替バックエンドに落ちることがあるため、このスクリプトはその場合に平文保存を避けて
エラーで止まります。`python -m keyring diagnose` でバックエンドを確認してください。

**方法B: 環境変数に入れる**

```powershell
# Windows PowerShell（現在のセッションのみ）
$env:MF_API_KEY = "発行されたAPIキー"
```

```bash
# macOS / Linux
export MF_API_KEY="発行されたAPIキー"
```

環境変数 `MF_API_KEY` がある場合はそちらが優先されます。サーバーで無人実行する場合は、
権限600の `EnvironmentFile` や systemd の `LoadCredentialEncrypted` 等で渡してください。

APIキーはコード・設定ファイル・リポジトリ・同期フォルダに**絶対に書かない**でください。
漏れた場合はアプリポータルで即座に無効化し、再発行してください。

### 2. 設定ファイル

`config.example.json` を `config.json` にコピーして編集します（`config.json` は `.gitignore` 済み）。

```json
{
  "office_code": "1234-5678",
  "monthly_amount_tax_included": 660000,
  "amount_overrides_tax_included": {
    "2027-04": 715000
  },
  "debit_account_name": "売掛金",
  "credit_account_name": "売上高",
  "debit_sub_account_name": null,
  "credit_sub_account_name": null,
  "tax_name": "課税売上 10%",
  "trade_partner_code": null,
  "remark_template": "{year}年{month}月分 売上"
}
```

| 項目 | 意味 |
|---|---|
| `office_code` | 事業者番号（`1234-5678` 形式）。`--list-offices` で確認できる |
| `monthly_amount_tax_included` | 毎月の売上金額（**税込**）。単価 600,000円＋消費税なら 660,000 |
| `amount_overrides_tax_included` | 単価改定などで金額が変わる月だけ上書きする |
| `debit_account_name` / `credit_account_name` | 借方・貸方の勘定科目名（正式名称） |
| `debit_sub_account_name` / `credit_sub_account_name` | 補助科目名。使わない場合は `null` |
| `tax_name` | 税区分の正式名称。省略すると科目の既定税区分が使われ、古い税率のまま残っていることがあるため明示推奨。免税事業者など課税売上でない場合は実態に合わせて変更する |
| `trade_partner_code` | 取引先コード（借方に付ける）。使わない場合は `null` |
| `remark_template` | 摘要。`{year}` `{month}` が置換される |

科目名・税区分名は次のコマンドで正式名称を確認できます。

```bash
python mf_monthly_sales.py --list-offices
python mf_monthly_sales.py --list-accounts
python mf_monthly_sales.py --list-taxes
```

## 使い方

まず `--dry-run` で判定だけ確認するのがおすすめです。

```bash
# 2026年4月〜2026年12月の判定だけ表示（登録しない）
python mf_monthly_sales.py 2026-04 2026-12 --dry-run

# 登録する（対象月の一覧を表示して確認プロンプトが出る）
python mf_monthly_sales.py 2026-04 2026-12

# 確認を省略する／金額を一時的に上書きする
python mf_monthly_sales.py 2027-01 2027-03 --amount 660000 --yes
```

出力例:

```text
2026-04: 登録済み（このスクリプトで登録済み）
    既存: 2026-04-30 / 2026年4月分 売上 [mf-monthly-sales:2026-04] / id=...
2026-05: 未登録 -> 2026-05-31 に 660,000円（税込）で登録
2026-06: 要確認のため登録しません（同じ月に売上科目の仕訳があるが、金額・摘要が一致しない。…）
```

終了コード: `0` 正常 / `1` エラー / `2` 要確認の月が残っている。

## 登録済み判定の仕組み

会計APIには冪等キー（重複登録を防ぐ仕組み）がないため、登録前にその月の仕訳をすべて取得して判定します。

1. **このスクリプトで登録した仕訳**: メモに `[mf-monthly-sales:YYYY-MM]`、タグに `sales-YYYY-MM` が入っているので確実に判定できる
2. **手入力などの既存仕訳**: 同じ月に、貸方が売上科目で、摘要に「2026年4月」等の月表示がある、または金額（税込／税抜展開後のどちらか）と借方科目が一致すれば登録済みとみなす
3. **曖昧な場合**: 同じ月に売上科目の仕訳はあるが金額・摘要が一致しない場合は「要確認」として登録しない。内容を確認して問題なければ `--force` で登録する

仕訳一覧APIは「指定日を含む会計期間」の仕訳しか返さないため、月ごとに分けて取得しています（期をまたいでも漏れません）。

## 注意点

- **金額は税込で指定**します。APIへ送る金額は税込として解釈され、税抜経理ならマネーフォワード側で税抜金額に展開されます。仮受消費税の行を自分で作る必要はありません。
- 登録は売上計上（売掛金／売上高）だけです。**入金時の仕訳（普通預金／売掛金）は対象外**です。
- 稼働時間による超過・控除精算がある契約では、精算分は別途調整が必要です。
- 通信エラーで登録結果が分からない場合は、自動再送しません。仕訳帳を確認してから同じコマンドを再実行してください（登録済みならスキップされます）。
- 会計APIのレート制限は毎秒3回までで、スクリプト側で間隔を空けています。
- 2026年11月7日〜2027年1月5日は毎日1:00〜6:00（日本時間）に会計APIが停止する告知が出ています。その時間帯は実行しないでください。
- 締め済みの会計期間や、未来月の登録可否はマネーフォワード側の設定に従います。エラーになった場合はメッセージを確認してください。

## テスト

```bash
python -m unittest discover -s tests -v
```

API仕様: [マネーフォワード クラウド会計API](https://developers.api-accounting.moneyforward.com/)

## ライセンス

[MIT License](LICENSE)
