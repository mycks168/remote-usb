# remote-usb 検証結果

開発環境の Python 3.13.11 で実行。実機の USB 列挙・再起動・入力は未確認。

```text
uv run pytest
28 passed
234 statements, 64 branches, 0 missed, 100% coverage

uv run ruff check *.py tests --preview --extend-select PLR1702 --config lint.pylint.max-returns=4 --config lint.pylint.max-nested-blocks=3
All checks passed!

uv run mypy *.py tests
Success: no issues found in 4 source files

uv run vulture *.py tests --min-confidence 60
指摘なし

uv run deptry .
Success! No dependency issues found.

npx -y jscpd *.py tests --min-tokens 50 --min-lines 5 --threshold 1 --reporters console
0 clones, 0.00% duplicated tokens
```

| 品質ゲート | 結果 | 指摘件数 |
|---|---|---|
| 大きさ・複雑度 | 合格。全ファイル 400 行未満、ネスト深さ 3 以下 | 0 |
| 規約・依存 | 合格。型チェック合格、他プロジェクトへのコード依存なし | 0 |
| 重複 | 合格 | 0 |
| デッドコード・依存 | 合格 | 0 |

systemd ユニットは隔離したルートで systemd-analyze verify により構文と依存関係を確認し、終了コード 0。
基本ターゲットと実行ファイルは検査用の代替を使用しており、実機の起動試験を代替するものではない。
資材の名称・接続先は一般名称と設定例を用いる。実環境の設定とキャッシュは配布しない。
