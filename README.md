# 共テ地理 模試（公開版）

共通テスト「地理総合，地理探究」形式のオリジナル模試（6大問・30問・100点）を、
誰でもリンクから受験でき、ニックネーム制のランキングが付いたWebアプリです。
Python 3 標準ライブラリのみで動作します（追加インストール不要）。

## ローカルで動かす

```bash
cd geo-mock-public
python3 server.py          # http://localhost:8000 を開く
```

ポートは環境変数 `PORT` で変更できます（Render 等のホスティングでは自動で渡されます）。
データ（ユーザー・保存中の回答・スコア）は同じフォルダの `data.sqlite3` に自動作成されます。

## Render（無料枠）へのデプロイ手順

1. このフォルダを GitHub リポジトリに push する
2. Render にログインし、New → Web Service でリポジトリを選ぶ
   （`render.yaml` があるので Blueprint として読み込むのが簡単）
3. Runtime: Python / Start Command: `python3 server.py` を確認して Create
4. 発行された URL（https://geo-mock-public.onrender.com など）を共有する

注意：Render 無料枠ではファイルシステムが再デプロイ時に消えるため、
`data.sqlite3` のランキングはリセットされることがあります。永続化が必要な場合は
有料プランの Persistent Disk をマウントし、`server.py` の `DB_PATH` をそのパスに変更してください。
また無料枠は一定時間アクセスがないとスリープし、初回アクセスに30〜60秒かかります。

## 機能

- 初回訪問時にニックネーム登録（端末の localStorage にトークンを保存、変更可）
- 本番モード：60分タイマー、回答はサーバーへ自動保存、再開対応（タイマーは閉じている間も進行し、時間切れで自動提出）
- 練習モード：1問ごとに即時フィードバックと解説（ランキング対象外）
- 提出後：素点100点満点、京大換算（×0.5）、大問別スコア、全問レビュー
- ランキング：本番モードの結果を点数順（同点は早い順）に上位50件＋自分のベスト表示

## ファイル構成

- `server.py` … サーバー本体（http.server + sqlite3）
- `index.html` … フロントエンド（単一ページ）
- `questions.json` … 問題データ（生成元は `gen_questions.py`）
- `render.yaml` … Render 用設定
