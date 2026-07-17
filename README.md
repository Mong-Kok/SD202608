### 環境構築・セットアップ・スマートフォン接続手順 (`README.md` としてもご利用いただけます)

このWEBアプリを開発環境（MacOS、Anaconda）でセットアップし、スマートフォンからテストするための手順です。

#### 1. Conda仮想環境の構築
MacOSのターミナルを起動し、以下のコマンドを実行します。

```bash
# 新しいConda環境をPython 3.11で作成
conda create -n exif_assistant python=3.11 -y

# 作成した環境をアクティベート
conda activate exif_assistant
```

#### 2. ライブラリのインストール
作成したプロジェクトディレクトリに移動し、 `requirements.txt` からライブラリをインストールします。

```bash
pip install -r requirements.txt
```

#### 3.1 Gemini APIキーの確認・取得方法

Gemini APIキーは、Googleが提供する開発者向けツール **Google AI Studio** から取得・確認できます。

1. **Google AI Studioにアクセスする**
   ブラウザで以下のURLを開き、お持ちのGoogleアカウントでログインします。
   * [Google AI Studio (aistudio.google.com)](https://aistudio.google.com/)

2. **APIキーの発行・確認画面へ進む**
   画面左側にあるメニューから **「Get API key」**（または日本語で「APIキーを取得」）をクリックします。

3. **APIキーを作成する**
   * 画面内の **「Create API key」**（または「APIキーを作成」）ボタンをクリックします。
   * 必要に応じて、既存のGoogle Cloudプロジェクトを選択するか、新しくプロジェクトを作成します。
   * **「Create API key in existing project」**（既存のプロジェクトでAPIキーを作成）を選択して実行します。

4. **キーをコピーする**
   生成された **`AIzaSy`** から始まる英数字の長い文字列が、あなたのGemini APIキーです。右側にあるコピーアイコンをクリックしてキーを控え、安全な場所に保存してください。


#### 3.2 ngrokの認証トークン（Authtoken）の確認・取得方法

ngrokの認証トークン（Authtoken）は、**ngrokのコントロールパネル（ダッシュボード）** から取得・確認できます。

1. **ngrokダッシュボードにアクセスする**
   ブラウザで以下のURLを開き、ご自身のアカウント（GitHub、Google、またはメールアドレス等）でログインします。
   * [ngrok Dashboard (dashboard.ngrok.com)](https://dashboard.ngrok.com/)

2. **認証トークン画面へ進む**
   * ログイン後、左側のメニューから **「Getting Started」** を展開し、**「Your Authtoken」** をクリックします。
   * もしくは、ログインした状態で直接以下のURLにアクセスすることでも確認できます。
     * [ngrok - Your Authtoken (https://dashboard.ngrok.com/get-started/your-authtoken)](https://dashboard.ngrok.com/get-started/your-authtoken)

3. **Authtokenをコピーする**
   画面の「Your Authtoken」エリアに、英数字で構成された長いトークンが表示されます。右側の **「Copy」** ボタンをクリックして控えてください。

#### 3.3 環境変数の設定 (重要)

取得した各キーは、ターミナル（MacOSの「ターミナル」アプリなど）でWebアプリケーションを起動する前に、以下のように環境変数としてシステムに認識させます。
```bash
# Gemini APIキーの登録
export GEMINI_API_KEY="ここにご自身のAPIキーを貼り付け"

# 【任意】ngrokの認証トークンを設定（設定すると、アプリ起動時に自動でトンネルURLがログに出力されます）
export NGROK_AUTHTOKEN="ここにngrokのAuthtokenを貼り付け"
```

#### 4. WEBアプリの起動
起動を実行します。

```bash
python app.py
```

- **パソコンのみでテストする場合**: ブラウザで `http://127.0.0.1:5000` にアクセスしてください。
- **スマートフォンからテストする場合**:
  - `NGROK_AUTHTOKEN` を設定していた場合は、ターミナル上に：
    `[NGROK] スマホからアクセスするURL: https://xxxx-xxxx-xxxx.ngrok-free.app`
    のようにパブリックURLが出力されます。お手元のスマートフォンからそのURLにアクセスしてください。
  - トークンを環境変数に設定しなかった場合は、**別のターミナルタブ**を開き、以下のコマンドを打ちます。
    ```bash
    ngrok http 5000
    ```
    そこで表示される `Forwarding` 欄の `https://...` から始まるURLにスマートフォンから接続してください。

これで、スマートフォンから直接写真を撮影、またはライブラリから選択してアップロードし、Exifタグ（位置、向き、高度、加速度等）が正確に分析され、Gemini 2.5 Pro などのモデル によって深く知的な観光うんちくや解説文がスマートに生成されるようになります。