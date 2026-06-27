# 介護施設向けシフト自動生成アプリ

Windows 11上で動作する、介護職員向けのローカルWebアプリです。シフト期間は毎月16日から翌月15日で、OR-Tools CP-SATにより希望、公休、必要人数、夜勤派生を満たす勤務表を生成します。

## 基本操作

1. 「職員」「勤務区分」「必要人数」を編集し、画面右上の「まとめて保存」で原子的に保存します。職員の「生成対象」は自動生成への参加、勤務区分の「使用中／使用停止」は新規利用、必要人数の「適用中／適用停止」は生成条件への適用を表します。勤務可否は所属フロアと職員詳細の禁止設定で管理します。
2. 「シフト作成」で対象年・月を選び、その月の既定公休数を登録します。開始日は自動的に16日、終了日は翌月15日になります。
3. 「職員」の月別設定で公休・有休目標を編集します。「月既定」を使用する職員の公休数は、その月の既定公休数に追従します。
4. 勤務希望グリッドへ直接入力するか、ExcelからTSV形式で貼り付けます。曖昧な勤務記号は候補確認後に適用され、不明値があれば貼付全体を取り消します。
5. 自動生成後の勤務表では矩形選択、一括設定、コピー・貼付、Undo・Redoが使えます。「新版として保存」で全変更を1つの版として保存します。

職員マスターExcelでも職員コードは空欄で構いません。夜勤可否と夜勤回数に矛盾がある行は、DBを更新せず取込エラーにします。

現在の画面、対象期間、保存版、フィルターはURLとブラウザ内へ保存されます。未保存の変更がある状態で画面移動、戻る・進む、再読込を行うと警告します。

対象期間を削除すると、希望、公休設定、生成版、確定版、割当、警告も完全削除されます。削除には対象月の入力確認が必要で、削除直前にローカルバックアップが自動作成されます。復元が必要な場合は「保存・同期」のバックアップ一覧を使用します。

## 開発環境

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
npm install
npm run build
python -m shift_planner
```

ブラウザで `http://127.0.0.1:8765` を開きます。

## テスト

```powershell
npm test
npx tsc --noEmit
python -m pytest
npm run build
python scripts/benchmark_synthetic.py --limit 300
```

匿名24名・31日・1日16勤務枠の合成データで、生成時間と独立検証結果を確認します。実データ受入試験は専用マスターテンプレート取込後に別途実施します。

## データ保護

- 稼働中のSQLite DBはPCローカルへ置きます。
- NAS利用時はローカル作業コピーと同期し、NAS上のDBを直接開きません。
- `data/`、`instance/`、Excel、DB、ログはGit管理外です。

## Windows配布

```powershell
.\scripts\build_windows.ps1
```

`dist\ShiftPlanner\ShiftPlanner.exe`を含むone-folder配布物を生成します。

## 自動更新

NASの`ShiftPlannerRelease`へ、one-folderの内容を直下に格納した`package.zip`と、次の項目を持つ`manifest.json`を置きます。

- `version`
- `package_sha256`
- Ed25519秘密鍵で正規化JSONへ署名したBase64形式の`signature`

各PCのデータフォルダへ対応する`update-public-key.pem`を配置します。起動時に署名とSHA-256を検証し、新版なら終了後にインストールフォルダを入れ替えて再起動します。適用失敗はデータフォルダの`updates\apply-update.log`、検出失敗は`update-error.log`へ記録します。
