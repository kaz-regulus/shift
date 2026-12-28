# ShiftPlanner 開発引き継ぎ

1. Codex Cloud で対象リポジトリだけを接続。Python 3.14（または uv）と Node 22 を用意し、セットアップ欄で bash scripts/cloud_setup.sh を実行。各シェルで source .venv/bin/activate を実行する。実データ・本番鍵は設定しない。
2. 初回はPC停止中に git rev-parse HEAD とテスト手順の確認だけ依頼。作業は最新の develop から feature/* または fix/* を作るか、既存PRの作業ブランチを引き継ぐ。別端末で同じブランチを同時更新しない。
3. GitHub CLI、Git書込み、ネットワークが使える環境は AGENTS.md の手順を使用。制限されたクラウドでは python scripts/verify.py を実行し、CodexのPR作成機能で差分を確認。書込みできない場合は停止し、トークンをチャットへ貼らない。検査は実名を完全には判別できないため人による確認も必要。
4. PR は Windows で検査後に匿名環境で起動・更新試験。Actionsの成果物内 preview.txt と ZIP のSHA256を照合し MAINTENANCE_PREVIEW.md に従う。試験失敗時は旧版を使用しPRを修正する。公開リポジトリのため業務情報をPRや出力に含めない。
5. mainへの統合後は同一SHAの検査と社用PC確認をやり直す。rehearse.yml は署名も公開もしない。本人の検証申告と版番号・SHAで試験する。既存release.ymlは別経路で自動連動しない。正式配布は別途承認・成果物照合まで実行しない。
