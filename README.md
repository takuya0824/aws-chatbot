# AWS Bedrock Chatbot

Amazon Bedrock の Claude Haiku 4.5 と会話できる、サーバーレスのシンプルなチャットボット。

## 主な機能

- ブラウザのチャット画面から Claude Haiku 4.5 と会話する。返事は生成された分から WebSocket で少しずつ表示する（Bedrock ConverseStream API）
- 最新の情報が必要な質問では、Claude が自分で判断して Web を検索し（[Tavily](https://tavily.com) を tool use で呼ぶ）、結果と出典の URL を踏まえて答える。検索は 1 回のメッセージで 3 回まで
- 会話履歴を DynamoDB に保存し、直近 10 往復を踏まえて応答する（履歴は TTL で 1 日後に自動削除）
- セッション ID をブラウザの localStorage に保持し、再訪時も同じ会話を続ける
- 認証なしで公開するため、API Gateway のスロットリング（10 req/s, burst 20）とメッセージの長さの上限（2,000 文字）で料金の急増を抑える
- Bedrock の推定料金（使ったトークン数から計算）とエラー（Lambda・Bedrock の呼び出しの失敗）をアラームで見張り、CloudWatch のダッシュボードにまとめる
- `cdk deploy` 1 回でインフラ・Lambda・フロントエンドをまとめてデプロイし、`cdk destroy` でデータとログごと片付く（Lambda のログは 1 週間で消える）

## スクリーンショット

![チャット画面](./docs/images/screenshot.png)

## 技術スタック

| レイヤー | 技術 | バージョン |
|---|---|---|
| フロントエンド | HTML / CSS / Vanilla JavaScript（ビルド不要） | - |
| バックエンド | Python（AWS Lambda） | Python 3.12 |
| LLM | Amazon Bedrock（ConverseStream API、JP クロスリージョン推論プロファイル） | Claude Haiku 4.5 |
| データベース | Amazon DynamoDB（オンデマンド課金 + TTL） | - |
| API | Amazon API Gateway（WebSocket API） | - |
| Web 検索 | Tavily Search API（キーは AWS Systems Manager Parameter Store の SecureString） | - |
| ホスティング | Amazon S3 + CloudFront（OAC） | - |
| 監視 | Amazon CloudWatch（埋め込みメトリクス形式・アラーム・ダッシュボード）+ Amazon SNS | - |
| IaC | AWS CDK（Python） | aws-cdk-lib 2.170 以上 |
| 認証 | なし | - |

## アーキテクチャ構成図

![アーキテクチャ構成図](./docs/images/architecture.png)

- 画面（HTML / CSS / JS）は、CloudFront から非公開の S3 バケットを OAC 経由で配信する
- チャットは CloudFront を通らず、ブラウザが API Gateway の WebSocket API に直接つなぐ。Lambda が DynamoDB から履歴を読み、Bedrock の ConverseStream API を呼び、返事の断片を WebSocket でブラウザに送る
- Claude が検索を求めたときだけ、Lambda が Parameter Store から Tavily のキーを読んで検索し、結果を Claude に返して答えを続けさせる
- Lambda は使ったトークン数をログに書き（埋め込みメトリクス形式）、CloudWatch のアラームが推定料金とエラーを見張って SNS で通知する

## 設計の判断

| 判断 | 理由 |
|---|---|
| 返事のストリーミングに WebSocket API を使う | Python の Lambda は HTTP のレスポンスストリーミングに対応していない。Lambda から API Gateway の管理 API（`post_to_connection`）で断片を送れば、言語を変えずに少しずつ表示できる |
| 断片を 0.2 秒ごとにまとめて送る | トークンごとに `post_to_connection` を呼ぶと、長い返事で呼び出しが数百回になり、Lambda の実行時間が延びる（検証では 30 秒のタイムアウトを超えた）。まとめても画面の見え方はほとんど変わらない |
| Web 検索は Tavily を tool use で呼ぶ | Bedrock 自体の Web 検索は、東京リージョンの Claude では使えない。tool use なら、検索するかどうか・何を検索するかを Claude が決め、検索しない質問では余計な時間と料金がかからない |
| JP のクロスリージョン推論プロファイルを使う | Claude Haiku 4.5 は東京リージョンでモデル ID を直接指定してオンデマンドで呼べない。JP のプロファイルなら、処理は東京と大阪の中だけで行われる |
| 会話履歴は Bedrock の呼び出しに成功したときだけ、質問と返事をまとめて保存する | Converse API は user と assistant が交互に並んだ履歴しか受け付けない。失敗した質問だけが残ると、次からの呼び出しがすべて失敗する |
| 認証を付けない | ポートフォリオとして、誰でもすぐ触れることを優先した。そのかわり、流量制限・メッセージの長さの上限・推定料金のアラームで、使われすぎたときの被害を抑えて気づけるようにしている |
| `cdk destroy` でデータとログまで消える | 使うときだけデプロイし、使い終わったら何も残さず片付けられるようにした。Lambda が自分で作るロググループはスタックの外に残るので、すべてスタックで作り、Lambda にはロググループを作る権限を与えていない |

本番で多くの人に使ってもらうなら、次を加えます。

- Amazon Cognito などで認証を付け、ユーザーごとに履歴と利用量を分ける
- ユーザーごとに 1 日のメッセージ数を数えて上限を設ける（AWS WAF は WebSocket API に付けられないため、アプリ側で数える）
- 返事の Markdown を整形して表示する（今はテキストのまま表示している）

## 費用の目安

使った分だけ課金されるサービスで組んでいるので、使わなければ費用はほとんどかかりません。費用の大半は Bedrock の料金です。

| サービス | 料金のかかり方 |
|---|---|
| Bedrock（Claude Haiku 4.5） | 入力 100 万トークンあたり 1 USD、出力 100 万トークンあたり 5 USD。1 回のメッセージで入力が 2,000、出力が 500 トークンなら、約 0.0045 USD。Web 検索をすると、検索結果の分だけ入力が増え、モデルを 2 回以上呼ぶ |
| Tavily | 無料プランは月 1,000 回まで |
| Lambda・API Gateway・DynamoDB・S3・CloudFront | リクエスト数とデータ量に応じた従量課金。個人で試す程度の量なら、ほぼかからない |
| CloudWatch | カスタムメトリクス 4 つ、アラーム 2 つ、ダッシュボード 1 つ。無料枠の範囲に収まる量にしている |

料金の急増に備えて、推定料金が 1 時間に 1 USD を超えるとアラームが鳴ります（`BedrockCostAlarm`）。

## ディレクトリ構成

```
aws-chatbot/
├── frontend/               # 静的チャット UI（ビルド不要。config.js はデプロイ時に CDK が生成）
│   ├── index.html
│   ├── script.js           # チャットの送受信・セッション ID の管理
│   └── style.css
├── backend/
│   ├── lambda/
│   │   └── app.py          # Bedrock の返事を WebSocket で流す + DynamoDB の履歴の読み書き
│   ├── tests/              # Lambda のテスト（pytest。DynamoDB は moto、Bedrock と WebSocket の送信は偽物に差し替え）
│   └── requirements-dev.txt
├── infra/                  # AWS CDK（Python）
│   ├── app.py              # CDK アプリのエントリポイント（リージョンの指定など）
│   ├── infra_stack.py      # DynamoDB / Lambda / API Gateway / S3 / CloudFront / 監視の定義
│   ├── github_oidc_stack.py # GitHub Actions からデプロイするための OIDC プロバイダーと IAM ロール
│   ├── tests/              # スタックのテスト（CDK の assertions）
│   ├── cdk.json
│   ├── requirements.txt
│   └── requirements-dev.txt
├── .github/workflows/
│   ├── deploy.yml          # テストと cdk synth、main への push で cdk deploy
│   └── branch-policy.yml   # PR の向きとブランチ名の検査
├── docs/images/            # README の画像（アーキテクチャ構成図・スクリーンショット）
└── LICENSE                 # MIT License
```

## 必要な環境

| ツール | バージョン |
|---|---|
| AWS アカウント + デプロイ権限を持つ IAM クレデンシャル | `aws configure` 済み |
| AWS CLI | v2 |
| Node.js | CDK CLI を `npx` で実行するため |
| Python | 3.12 |

## セットアップ手順

### 1. Bedrockのモデル利用準備（初回のみ）

AWS アカウントごとに 1 回だけ必要。

- 「Model access」ページでの事前有効化は不要（モデルは初回呼び出し時に自動で有効化される）
- ただし **Anthropic モデルは初回利用時に利用目的（use case）フォームの提出が必須**。未提出のまま呼び出すと `ResourceNotFoundException: Model use case details have not been submitted for this account.` になる
- AWS コンソール（リージョン: 東京）→ Amazon Bedrock →「Model catalog」→ **Claude Haiku 4.5** を開き、Playground などで一度呼び出そうとすると表示されるフォームを入力・送信する
- 反映まで最大 15 分ほどかかる

### 2. AWSインフラのデプロイ（AWS CDK）

以下は実際にローカル環境からデプロイした際に使用したコマンドです
（`<AWS_ACCOUNT_ID>` は自分のAWSアカウントIDに読み替えてください）。

```bash
# AWS CLI / Node.js / Python が使えるか確認
which aws node python3
aws --version

# AWS認証情報が有効か確認（アカウントIDやIAMユーザーが表示されればOK）
aws sts get-caller-identity
```

```jsonc
// 出力例（値はダミー）
{
  "UserId": "AIDAEXAMPLE1234567890",
  "Account": "<AWS_ACCOUNT_ID>",
  "Arn": "arn:aws:iam::<AWS_ACCOUNT_ID>:user/your-iam-user"
}
```

`aws configure` が未設定の場合は、先にIAMユーザー（またはSSO）のクレデンシャルを設定してください。

```bash
# Python仮想環境の作成とCDK依存パッケージのインストール
cd infra
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

CDK CLI（`cdk`コマンド）をグローバルインストールしていない場合は、`npx`経由でそのまま実行できます
（`npm install -g aws-cdk` 済みなら以下の `npx --yes aws-cdk@2` は単に `cdk` に読み替え可）。

```bash
# テンプレートが正しく合成できるか確認（AWSへの変更は発生しない）
npx --yes aws-cdk@2 synth

# 初回のみ：CDKが使うS3バケット等をアカウント・リージョンに作成
npx --yes aws-cdk@2 bootstrap aws://<AWS_ACCOUNT_ID>/ap-northeast-1

# 実際にデプロイ（承認プロンプトをスキップする場合は --require-approval never）
npx --yes aws-cdk@2 deploy AwsChatbotStack --require-approval never
```

デプロイが完了すると、以下がターミナルに出力されます。

```text
Outputs:
AwsChatbotStack.SiteURL = https://xxxxxxxxxxxxxx.cloudfront.net
AwsChatbotStack.TableName = AwsChatbotStack-ChatHistoryTableXXXXXXXX-XXXXXXXXXXXX
AwsChatbotStack.WebSocketURL = wss://xxxxxxxxxx.execute-api.ap-northeast-1.amazonaws.com/prod
AwsChatbotStack.AlarmTopicArn = arn:aws:sns:ap-northeast-1:<account-id>:AwsChatbotStack-AlarmTopicXXXXXXXX-XXXXXXXXXXXX
```

- `SiteURL` — チャット画面のCloudFront URL（ブラウザでこれを開く）
- `TableName` — DynamoDBテーブル名
- `WebSocketURL` — チャットの送受信に使う WebSocket API のエンドポイント
- `AlarmTopicArn` — アラームの通知先の SNS トピック

アラームをメールで受け取るには、デプロイのあとに一度だけ SNS トピックを購読します（メールアドレスをリポジトリに置かないよう、購読はコードに含めていません）。届いた確認メールのリンクを開くと有効になります。

```bash
aws sns subscribe --protocol email --notification-endpoint <your-email> \
  --topic-arn "$(aws cloudformation describe-stacks --stack-name AwsChatbotStack \
    --query "Stacks[0].Outputs[?OutputKey=='AlarmTopicArn'].OutputValue" --output text)"
```

| アラーム | 鳴る条件 |
|---|---|
| `BedrockCostAlarm` | 1 時間に使ったトークン数から計算した Bedrock の推定料金が 1 USD 以上（Claude Haiku 4.5 の定価、入力 1 USD・出力 5 USD / 100 万トークンで計算） |
| `ChatErrorAlarm` | 5 分間に 1 回でも、Lambda がエラーで終わった、または Bedrock の呼び出しに失敗した（Lambda が `ModelErrors` として記録） |

CloudWatch のダッシュボード `aws-chatbot` で、推定料金・トークン数・Web 検索の回数・WebSocket の接続数とメッセージ数・エラー数・Lambda の実行時間を見られます。

Web 検索を使うには、[Tavily](https://tavily.com) でアカウントを作って API キーを発行し、Parameter Store に保存します（無料プランは月 1,000 回まで。キーはリポジトリに置きません）。キーがなければ検索せずに答えます。保存したキーは、次のメッセージから使われます。

```bash
aws ssm put-parameter --name /bedrock-chatbot/tavily-api-key --type SecureString --value '<APIキー>'
```

フロントエンドはS3+CloudFrontへの`BucketDeployment`でCDKが自動的にアップロードするため、
別途ビルド・デプロイコマンドを実行する必要はありません（`config.js`に`WebSocketURL`がデプロイ時に自動注入されます）。

### 3. 動作確認

`SiteURL`をブラウザで開くだけで動作します（静的サイトなのでローカルビルドは不要）。

フロントエンドを経由せず、[wscat](https://github.com/websockets/wscat) で WebSocket API に直接つないで確認することもできます。

```bash
npx --yes wscat -c "<WebSocketURLの値>"
> {"action": "sendMessage", "message": "こんにちは、自己紹介してください"}
```

正常なら、返事が少しずつ届き、最後に `done` が届きます。

```text
< {"type": "delta", "text": "こんにちは"}
< {"type": "delta", "text": "！私は"}
...
< {"type": "done", "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"}
```

同じ`session_id`を指定して再度送信すると、会話履歴（DynamoDB）を踏まえた応答になっているか確認できます。

```text
> {"action": "sendMessage", "session_id": "<上で返ってきたsession_id>", "message": "さっき何て自己紹介した？"}
```

Web 検索をしたときは、その間に `{"type": "status", "text": "「...」を検索しています"}` が届きます。エラーのときは `{"type": "error", "error": "..."}` が届きます。

### 4. GitHub Actions の変数と Secret の設定（自動デプロイを使う場合）

main への push で GitHub Actions から `cdk deploy` するには、次を行います。変数を登録しなければ、デプロイはスキップされます。

GitHub Actions は OIDC で IAM ロールを引き受けて AWS にデプロイするので、アクセスキーは使いません。ロールは `AwsChatbotGitHubOidcStack` で作ります。

- 引き受けられるのは、このリポジトリの `main` ブランチで動くワークフローだけ
- ロールに付けるのは、`cdk bootstrap` が作ったロール（`cdk-hnb659fds-*`）を引き受ける権限だけ

```bash
cd infra
npx --yes aws-cdk@2 deploy AwsChatbotGitHubOidcStack
```

OIDC プロバイダーは AWS アカウントに 1 つしか作れません。ほかのプロジェクトですでに作っている場合は、`github_oidc_stack.py` で既存のプロバイダーを参照するように変えてください。

リポジトリの **Settings → Secrets and variables → Actions** に、次の 2 つを登録します。

| 名前 | 種類 | 説明 |
|---|---|---|
| `AWS_DEPLOY_ROLE_ARN` | Variable | `AwsChatbotGitHubOidcStack` の出力 `DeployRoleArn`（`arn:aws:iam::<account-id>:role/aws-chatbot-github-actions`）。未登録だとデプロイはスキップされる |
| `AWS_ACCOUNT_ID` | Secret | AWS のアカウント ID。ワークフローでは値を使わず、ログで伏せるためだけに参照する |

リポジトリは公開していて、Actions のログは誰でも読めます。アカウント ID はロールの ARN やスタックの ARN に含まれ、変数の値はログで伏せられません。Secret に登録した値は、ログのどこに出ても（文字列の一部でも）`***` に置き換わります。`AWS_DEPLOY_ROLE_ARN` だけを登録して `AWS_ACCOUNT_ID` を登録しないと、デプロイは最初に止まります。

```bash
gh variable set AWS_DEPLOY_ROLE_ARN --body "$(aws cloudformation describe-stacks --stack-name AwsChatbotGitHubOidcStack \
  --region ap-northeast-1 --query "Stacks[0].Outputs[?OutputKey=='DeployRoleArn'].OutputValue" --output text)"
aws sts get-caller-identity --query Account --output text | gh secret set AWS_ACCOUNT_ID
```

## テスト

AWS にはつながずに、手元だけで動きます。

### Lambda

DynamoDB と Parameter Store は [moto](https://github.com/getmoto/moto) で、Bedrock・WebSocket への送信・Tavily はテストの中で作った偽物で差し替えています。

```bash
cd backend
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

確かめていること:

- メッセージが空・2,000 文字を超える・JSON が壊れているときはエラーを送り、Bedrock を呼ばない
- Bedrock の返事の断片を、届いた順に WebSocket で送り、最後に `done` を送る（最初の断片はすぐ送り、そのあとは 0.2 秒ごとにまとめて送る）
- `session_id` がなければ UUID を作って返し、user と assistant の発言を同じミリ秒でも順番どおりに保存する（TTL は 1 日後）
- 履歴は新しい 10 往復分だけを、古い順に Bedrock へ渡す
- Bedrock の呼び出しが（途中でも）失敗したらエラーを送り、履歴には何も保存せず、`ModelErrors` を記録する
- 返事の途中でブラウザが切断したら、そこで止めて何も保存しない（エラーとして数えない）
- 使ったトークン数と Web 検索の回数を CloudWatch の埋め込みメトリクス形式でログに書く
- Tavily のキーがあるときだけ検索の道具を渡し、Claude が検索を求めたら検索して結果を返し、返事を続ける（検索中は `status` を送る）。検索は 3 回まで、失敗したらそのことを Claude に伝える
- システムプロンプトに今日の日付（日本時間）を入れる
- キーは Parameter Store から読み、見つかったら Lambda のコンテナの中で使い回す（なければ次のメッセージでまた読む）

### インフラ（CDK）

```bash
cd infra
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

確かめていること:

- Lambda に JP の推論プロファイルの ID を渡している
- `bedrock:InvokeModelWithResponseStream` の権限が、推論プロファイルと東京・大阪のモデルだけに絞られている
- WebSocket API に接続・切断・`sendMessage` の経路があり、流量制限（10 req/s、burst 20）がかかっている
- Lambda に、WebSocket で返事を送る権限と、Bedrock をストリーミングで呼ぶ権限がある
- Lambda が読めるパラメータは、Tavily のキーの `/bedrock-chatbot/tavily-api-key` だけ
- DynamoDB の TTL が有効で、S3 バケットが非公開になっている
- すべての Lambda のロググループをスタックで作り、保存期間が 1 週間で、`cdk destroy` で消える
- 推定料金とエラー（Lambda のエラー + `ModelErrors`）のアラームが SNS トピックに通知し、トピックの購読はコードに含まれていない
- GitHub Actions 用のロールを引き受けられるのは、このリポジトリの main ブランチだけで、権限は `cdk bootstrap` のロールを引き受けることだけ

## CI/CD フロー

GitHub Actions で次のワークフローが動きます。

| ワークフロー | 動くとき | 内容 |
|---|---|---|
| `deploy.yml` | main・develop 向けの PR、main への push、手動実行で、`backend/`・`infra/`・`frontend/` を変えたとき（リリース PR の develop → main は除く） | `test`: Lambda とインフラのテスト（上の「テスト」と同じもの）と、`cdk synth` による CloudFormation テンプレートの合成。AWS の認証情報は使わない<br>`deploy`: main でだけ、`test` のあとに `cdk deploy AwsChatbotStack` を行う。変数 `AWS_DEPLOY_ROLE_ARN` がなければスキップする |
| `branch-policy.yml` | main・develop 向けのすべての PR | PR の向き（`feature/*`・`fix/*` → `develop`、`develop` → `main` など）とブランチ名の検査。通らないとマージできない |

API は認証なしで Bedrock を呼べるため、`cdk deploy` が表示する `SiteURL`・`WebSocketURL` は Actions のログに出しません。URL は手元から `aws cloudformation describe-stacks --stack-name AwsChatbotStack` で確認します。

## ライセンス

MIT License。詳細は [LICENSE](./LICENSE) を参照。
